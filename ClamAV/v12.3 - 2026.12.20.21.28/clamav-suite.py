#!/usr/bin/env python3
"""
ClamAV Suite - one PyQt6 front end for ClamAV on Linux (Fedora KDE first, others best effort)

  * Scan profiles : full system (ClamUI preset + all drives), home folder, quick scan (Downloads),
                    selected files/folders, and Custom (your own targets and exclusions)
  * Engines       : combined (clamd first, clamscan for files clamd could not read), clamd only,
                    clamscan only, all with parallel workers (default: 80% of the CPU threads)
  * Quarantine    : detections are moved into a root-only folder, listed, restorable, deletable
  * Housekeeping  : dependency check + install, signature update (also before every scan),
                    clamd start/stop/start-at-boot, config fixes, SELinux boolean
  * Scheduling    : systemd timer that runs this script headless as root
  * Vanished files: files deleted during a scan are listed; their parent folders can be rescanned
                    (or rescanned automatically, right after the scan)
  * Power         : optional sleep block while scanning (screen may still turn off) and an optional
                    shut down / restart / sleep after the scan, with a cancel countdown
  * Console       : a separate, resizable window shows everything live (scans, signature download
                    progress, installs), like a terminal

Run:      python3 clamav-suite.py
Headless: python3 clamav-suite.py --headless --profile home [--engine combined|clamd|clamscan]
                                  [--no-update] [--no-quarantine] [--config FILE]
Needs:    python3-pyqt6 (GUI only), clamav, clamd, clamav-freshclam, sudo
"""

import argparse
import codecs
import datetime
import fcntl
import json
import os
import pty
import pwd
import queue
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import traceback
import uuid
from dataclasses import dataclass
from pathlib import Path

HAVE_QT = False
if "--headless" not in sys.argv:
    try:
        from PyQt6 import QtCore, QtGui, QtWidgets
        HAVE_QT = True
    except ImportError:
        HAVE_QT = False

APP = "clamav-suite"
UNIT = "clamav-suite-scan"
CHUNK_FILES = 150              # clamd workers take chunks of this many files (small, so the tail balances)
CLAMSCAN_MB_PER_WORKER = 1800  # every clamscan process loads its own copy of the signatures
SCRIPT_PATH = os.path.realpath(__file__)

# filesystems that are not real storage (pruned when a profile scans "/")
VIRTUAL_FS = ["proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2", "securityfs",
              "debugfs", "tracefs", "configfs", "pstore", "bpf", "fusectl", "mqueue", "hugetlbfs",
              "binfmt_misc", "autofs", "ramfs", "efivarfs", "nsfs", "overlay", "squashfs",
              "fuse.portal", "fuse.gvfsd-fuse", "nfs", "nfs4", "cifs", "smb3", "fuse.sshfs", "fuse.rclone"]
REAL_FS = {"ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "ntfs", "ntfs3", "fuseblk", "exfat",
           "vfat", "udf", "iso9660", "reiserfs", "jfs", "zfs"}
# auto-quarantine leaves files under these paths for manual review (moving them can break the OS)
SYSTEM_PREFIXES = ("/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/etc/", "/boot/", "/opt/",
                   "/var/lib/flatpak/", "/var/lib/rpm/", "/var/lib/dpkg/")
FULL_EXCLUSIONS = ["/proc", "/sys", "/dev", "/run", "/tmp", "/var/cache", "/var/tmp"]
ROOT_COPY = "/usr/local/lib/clamav-suite/clamav-suite.py"   # optional root-owned copy for the schedule
AFTER_ACTION_DELAY = 60                                      # seconds to cancel a shutdown/restart/sleep


def default_quarantine_dir(home):
    return os.path.join(home, "clamav-suite", "quarantine")

PROFILE_ORDER = ["custom", "full", "home", "quick", "selected"]
PROFILE_NAMES = {
    "full": "Full system",
    "home": "Home folder",
    "quick": "Quick scan (Downloads)",
    "selected": "Selected files / folders",
    "custom": "Custom",
}
PROFILE_DESC = {
    "full": "Everything under / plus drives mounted under /run/media. Same exclusions as ClamUI's "
            "Full Scan (/proc /sys /dev /run /tmp /var/cache /var/tmp).",
    "home": "Your home folder. Skips ~/.cache and ~/.local/share/Trash (ClamUI's Home preset).",
    "quick": "Only the Downloads folder.",
    "selected": "Files and folders you pick below.",
    "custom": "Your own targets and exclusions (edit them with the button).",
}

DEFAULT_CONFIG = {
    "user_home": "",
    "log_dir": "",
    "quarantine_dir": "",
    "quarantine_ready": False,
    "auto_quarantine": True,
    "update_before_scan": True,
    "engine": "combined",
    "jobs": 0,                       # 0 = automatic (80% of the CPU threads)
    "keep_clamd_running": False,
    "show_console": True,
    "prevent_sleep": True,
    "auto_rescan_parents": False,
    "after_action": "poweroff",      # the choice in the list; the check box itself is never remembered
    "last_profile": "full",
    "selected_targets": [],
    "extra_exclusions": [],
    "custom_profile": {
        "targets": ["/"],
        "exclusions": ["/proc", "/sys", "/dev", "/run", "/tmp"],
    },
    "schedule": {"script": "", "install_copy": False, "exclusions": [], "enabled": False, "freq": "daily", "weekday": "Sun", "time": "03:00",
                 "profile": "home", "engine": "combined"},
}


# ----------------------------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------------------------

def stamp():
    return datetime.datetime.now().strftime("%Y%m%d%H%M%S")


def hms(seconds):
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def human_bytes(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def glob_escape(path):
    """find -path treats * ? [ ] \\ as pattern characters; paths must match literally."""
    return re.sub(r"([\\*?\[\]])", r"\\\1", path)


def which(name):
    found = shutil.which(name)
    if found:
        return found
    for d in ("/usr/sbin", "/usr/bin", "/sbin", "/bin", "/usr/local/bin", "/usr/local/sbin"):
        p = os.path.join(d, name)
        if os.path.exists(p) and os.access(p, os.X_OK):
            return p
    return None


def run_plain(argv, timeout=30):
    """Run an unprivileged command, never raising. Returns (rc, stdout, stderr)."""
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout)
        return (p.returncode, p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace"))
    except (OSError, subprocess.SubprocessError) as exc:
        return (127, "", str(exc))


def atomic_write(path, text, mirror_owner_of=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    if os.geteuid() == 0:                       # headless run as root: keep the user's ownership
        try:
            st = os.stat(mirror_owner_of or path.parent)
            os.chown(path, st.st_uid, st.st_gid)
        except OSError:
            pass


# ----------------------------------------------------------------------------------------------
# configuration
# ----------------------------------------------------------------------------------------------

def default_config_path():
    return Path(os.environ.get("CLAMSUITE_CONFIG") or (Path.home() / ".config" / APP / "config.json"))


class Config:
    def __init__(self, path=None):
        self.path = Path(path) if path else default_config_path()
        self.data = json.loads(json.dumps(DEFAULT_CONFIG))
        self.load()
        if not self.data["user_home"]:
            self.data["user_home"] = str(Path.home())
        if not self.data["log_dir"]:
            self.data["log_dir"] = self.data["user_home"]

    def load(self):
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for key, value in loaded.items():
            if isinstance(value, dict) and isinstance(self.data.get(key), dict):
                self.data[key].update(value)
            else:
                self.data[key] = value

    def save(self):
        atomic_write(self.path, json.dumps(self.data, indent=2))

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value

    @property
    def index_path(self):
        return self.path.parent / "quarantine_index.json"


# ----------------------------------------------------------------------------------------------
# privileges: every root command gets the password on stdin (works without a terminal)
# ----------------------------------------------------------------------------------------------

class Priv:
    def __init__(self):
        self.is_root = (os.geteuid() == 0)
        self.pw = None

    @property
    def ready(self):
        return self.is_root or self.pw is not None

    def verify(self, password):
        try:
            p = subprocess.run(["sudo", "-S", "-p", "", "-v"], input=(password + "\n").encode(),
                               capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return False
        if p.returncode == 0:
            self.pw = password
            return True
        return False

    def _wrap(self, argv):
        return list(argv) if self.is_root else ["sudo", "-S", "-p", ""] + list(argv)

    def popen(self, argv):
        """Streaming root process: stdout and stderr merged, password already delivered."""
        p = subprocess.Popen(self._wrap(argv), stdin=subprocess.DEVNULL if self.is_root else subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if not self.is_root:
            try:
                p.stdin.write((self.pw + "\n").encode())
                p.stdin.flush()
                p.stdin.close()
            except OSError:
                pass
        return p

    def run(self, argv, timeout=120):
        """Run a root command to completion. Returns (rc, stdout, stderr)."""
        try:
            p = subprocess.Popen(self._wrap(argv),
                                 stdin=subprocess.DEVNULL if self.is_root else subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            data = None if self.is_root else (self.pw + "\n").encode()
            out, err = p.communicate(input=data, timeout=timeout)
            return (p.returncode, out.decode(errors="surrogateescape"), err.decode(errors="replace"))
        except subprocess.TimeoutExpired:
            p.kill()
            return (124, "", "timed out")
        except OSError as exc:
            return (127, "", str(exc))


# ----------------------------------------------------------------------------------------------
# streaming a privileged command (live progress bars, like a real terminal)
# ----------------------------------------------------------------------------------------------

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _drain_buffer(buf, emit, final=False):
    """Split terminal output into finished lines ('line') and carriage-return updates ('live')."""
    while buf:
        m = re.search(r"[\r\n]", buf)
        if not m:
            break
        i = m.start()
        text = ANSI_RE.sub("", buf[:i])
        if buf[i] == "\n":
            emit("line", text)
            buf = buf[i + 1:]
        elif i + 1 >= len(buf) and not final:
            break                                   # a lone \r at the end may be the start of \r\n
        elif buf[i + 1:i + 2] == "\n":
            emit("line", text)
            buf = buf[i + 2:]
        else:
            if text.strip():
                emit("live", text)
            buf = buf[i + 1:]
    if final and buf:
        emit("line", ANSI_RE.sub("", buf))
        buf = ""
    return buf


def stream_command(priv, argv, emit, cancel_event=None, tty=True):
    """Run a privileged command and stream its output while it runs. emit(kind, text) gets 'line'
    for finished lines and 'live' for progress updates that overwrite themselves (download bars).
    Returns the exit code."""
    master = slave = None
    if tty:
        try:
            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 150, 0, 0))
            except OSError:
                pass
        except OSError:
            master = slave = None
    stdin = subprocess.DEVNULL if priv.is_root else subprocess.PIPE
    proc = None
    try:
        if master is not None:
            proc = subprocess.Popen(priv._wrap(argv), stdin=stdin, stdout=slave, stderr=slave, close_fds=True)
            os.close(slave)
            slave = None
            fd = master
        else:
            proc = subprocess.Popen(priv._wrap(argv), stdin=stdin, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, close_fds=True)
            fd = proc.stdout.fileno()
        if not priv.is_root:
            try:
                proc.stdin.write((priv.pw + "\n").encode())
                proc.stdin.close()
            except OSError:
                pass
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buf, idle, terminated = "", 0, False
        while True:
            if cancel_event is not None and cancel_event.is_set() and not terminated:
                proc.terminate()
                terminated = True
            ready, _, _ = select.select([fd], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    idle += 1
                    if idle >= 3:
                        break
                continue
            try:
                data = os.read(fd, 4096)
            except OSError:                          # EIO: every writer closed the pty
                break
            if not data:
                break
            buf = _drain_buffer(buf + decoder.decode(data), emit)
        _drain_buffer(buf + decoder.decode(b"", final=True), emit, final=True)
        try:
            return proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait()
    finally:
        for f in (master, slave):
            if f is not None:
                try:
                    os.close(f)
                except OSError:
                    pass


# ----------------------------------------------------------------------------------------------
# dependencies, packages, clamd service and config files
# ----------------------------------------------------------------------------------------------

DEPENDENCIES = [
    # binary, description, required
    ("clamscan", "ClamAV standalone scanner", True),
    ("clamdscan", "ClamAV daemon client", True),
    ("freshclam", "Signature updater", True),
    ("clamd", "ClamAV daemon", True),
    ("sudo", "Privilege escalation", True),
    ("systemctl", "Service and timer control", True),
    ("find", "File list builder", True),
    ("stdbuf", "Line-buffered scanner output (coreutils)", True),
    ("pkill", "Stops scan workers on Cancel (procps)", True),
    ("xdg-user-dir", "Locates your Downloads folder", False),
    ("notify-send", "Desktop notifications from scheduled scans", False),
]
CLAMAV_PACKAGES = {
    "dnf": ["clamav", "clamd", "clamav-freshclam"],
    "apt-get": ["clamav", "clamav-daemon", "clamav-freshclam"],
    "pacman": ["clamav"],
    "zypper": ["clamav"],
}


def check_dependencies():
    rows = []
    for binary, desc, required in DEPENDENCIES:
        path = which(binary)
        rows.append({"name": binary, "desc": desc, "required": required, "path": path, "ok": bool(path)})
    return rows


def package_manager():
    for pm in ("dnf", "apt-get", "pacman", "zypper"):
        if which(pm):
            return pm
    return None


def install_command(pm):
    pkgs = CLAMAV_PACKAGES.get(pm)
    if not pkgs:
        return None
    if pm == "dnf":
        return ["dnf", "install", "-y"] + pkgs
    if pm == "apt-get":
        return ["apt-get", "install", "-y"] + pkgs
    if pm == "pacman":
        return ["pacman", "-S", "--noconfirm"] + pkgs
    return ["zypper", "--non-interactive", "install"] + pkgs


def find_clamd_service():
    rc, out, _ = run_plain(["systemctl", "list-unit-files", "--no-legend", "--no-pager"], timeout=20)
    names = out.split()
    if "clamd@.service" in names:
        return "clamd@scan"
    if "clamav-daemon.service" in names:
        return "clamav-daemon"
    return None


def clamd_conf_path(service):
    candidates = (["/etc/clamd.d/scan.conf"] if service == "clamd@scan"
                  else ["/etc/clamav/clamd.conf"])
    candidates += ["/etc/clamd.d/scan.conf", "/etc/clamav/clamd.conf", "/etc/clamd.conf"]
    for c in candidates:
        if os.path.exists(c):
            return c
    return candidates[0]


def freshclam_conf_path():
    for c in ("/etc/freshclam.conf", "/etc/clamav/freshclam.conf"):
        if os.path.exists(c):
            return c
    return "/etc/freshclam.conf"


def default_socket(service):
    return "/run/clamd.scan/clamd.sock" if service == "clamd@scan" else "/var/run/clamav/clamd.ctl"


def conf_active(text):
    return [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith(("#", ";"))]


def conf_value(text, key):
    for line in conf_active(text):
        parts = line.split(None, 1)
        if parts[0] == key:
            return parts[1] if len(parts) > 1 else ""
    return None


def conf_issues(text, kind):
    issues = []
    lines = conf_active(text)
    if "Example" in lines:
        issues.append("The stock 'Example' line is active (the service refuses to start with it)")
    if kind == "clamd":
        socks = [l for l in lines if l.split()[0] == "LocalSocket"]
        tcp = any(l.split()[0] == "TCPSocket" for l in lines)
        if not socks and not tcp:
            issues.append("LocalSocket is not set")
        if len(socks) > 1:
            issues.append("LocalSocket is set more than once")
        if conf_value(text, "BytecodeTimeout") is None:
            issues.append("BytecodeTimeout is not set (60000 avoids 'bytecode run timed out' warnings)")
    return issues


def conf_fix(text, kind, socket_path):
    out, seen_sock = [], False
    for line in text.splitlines():
        s = line.strip()
        if s == "Example":
            out.append("#Example")
            continue
        if kind == "clamd" and s and not s.startswith(("#", ";")) and s.split()[0] == "LocalSocket":
            if seen_sock:
                continue
            seen_sock = True
        out.append(line)
    add = []
    if kind == "clamd":
        has_tcp = any(l.split()[0] == "TCPSocket" for l in conf_active(text))
        if not seen_sock and not has_tcp:
            add.append(f"LocalSocket {socket_path}")
        if conf_value(text, "BytecodeTimeout") is None:
            add.append("BytecodeTimeout 60000")
    if add:
        out += ["", f"# added by {APP}"] + add
    return "\n".join(out) + "\n"


def read_text_priv(priv, path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        rc, out, _ = priv.run(["cat", path], timeout=20) if priv.ready else (1, "", "")
        return out if rc == 0 else ""


def install_file_priv(priv, text, dest, mode="644"):
    """Write text to a root-owned destination via a temporary file and install(1)."""
    fd, tmp = tempfile.mkstemp(prefix=f"{APP}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        rc, _, err = priv.run(["install", "-m", mode, tmp, dest], timeout=30)
        return rc == 0, err.strip()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def fix_conf_file(priv, path, kind, service):
    text = read_text_priv(priv, path)
    if not text:
        return False, f"Could not read {path}"
    new = conf_fix(text, kind, default_socket(service))
    if new == text:
        return True, f"{path}: nothing to change"
    priv.run(["cp", "-a", path, f"{path}.bak-{stamp()}"], timeout=20)
    ok, err = install_file_priv(priv, new, path)
    return ok, (f"{path}: fixed (backup saved next to it)" if ok else f"{path}: {err}")


def selinux_state(priv):
    """Returns (enforcing, boolean_value) where boolean_value is True/False/None (None = n/a)."""
    getenforce = which("getenforce")
    if not getenforce:
        return False, None
    enforcing = run_plain([getenforce])[1].strip() == "Enforcing"
    if not enforcing or not which("getsebool"):
        return enforcing, None
    rc, out, _ = run_plain(["getsebool", "antivirus_can_scan_system"])
    if rc != 0:
        return enforcing, None
    return enforcing, out.strip().endswith("on")


class Daemon:
    def __init__(self, priv):
        self.priv = priv
        self.service = find_clamd_service()
        self.conf = clamd_conf_path(self.service)

    def refresh(self):
        self.service = find_clamd_service()
        self.conf = clamd_conf_path(self.service)

    def is_active(self):
        return bool(self.service) and run_plain(["systemctl", "is-active", "--quiet", self.service])[0] == 0

    def is_enabled(self):
        return bool(self.service) and run_plain(["systemctl", "is-enabled", self.service])[1].strip() == "enabled"

    def start(self):
        return self.priv.run(["systemctl", "start", self.service], timeout=300)

    def stop(self):
        return self.priv.run(["systemctl", "stop", self.service], timeout=120)

    def restart(self):
        return self.priv.run(["systemctl", "restart", self.service], timeout=300)

    def set_enabled(self, on):
        return self.priv.run(["systemctl", "enable" if on else "disable", self.service], timeout=60)

    def reload_signatures(self):
        return self.priv.run([which("clamdscan") or "clamdscan", "-c", self.conf, "--reload"], timeout=120)

    def wait_ready(self, cancel_event, seconds=180):
        """Ping clamd until it answers. Returns (ok, last_output)."""
        deadline = time.time() + seconds
        last = ""
        while time.time() < deadline and not cancel_event.is_set():
            rc, out, err = self.priv.run([which("clamdscan") or "clamdscan", "-c", self.conf, "--ping", "1:1"],
                                         timeout=30)
            last = (out + err).strip()
            if rc == 0:
                return True, last
            time.sleep(2)
        return False, last

    def max_threads(self):
        text = read_text_priv(self.priv, self.conf) if self.priv.ready else ""
        val = conf_value(text, "MaxThreads")
        return int(val) if val and val.isdigit() else 10


def database_version():
    rc, out, _ = run_plain([which("clamscan") or "clamscan", "--version"], timeout=60)
    return out.strip() if rc == 0 else "unknown"


def database_dir(priv):
    for cand in (freshclam_conf_path(), clamd_conf_path(find_clamd_service())):
        val = conf_value(read_text_priv(priv, cand), "DatabaseDirectory") if os.path.exists(cand) else None
        if val:
            return val
    return "/var/lib/clamav"


# ----------------------------------------------------------------------------------------------
# scan profiles and the file list
# ----------------------------------------------------------------------------------------------

def xdg_downloads(home):
    exe = which("xdg-user-dir")
    if exe:
        rc, out, _ = run_plain([exe, "DOWNLOAD"])
        val = out.strip()
        if rc == 0 and val and val != home and os.path.isdir(val):
            return val
    return os.path.join(home, "Downloads")


def detect_drive_mounts():
    """Real drives mounted under /run/media (KDE/GNOME automount). / already reaches /mnt and /media."""
    found = []
    try:
        with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[1])
                if parts[2] in REAL_FS and mp.startswith("/run/media/"):
                    found.append(mp)
    except OSError:
        pass
    return found


def resolve_profile(key, cfg, override_targets=None):
    home = cfg["user_home"]
    prof = {"key": key, "name": PROFILE_NAMES[key], "desc": PROFILE_DESC[key],
            "targets": [], "exclusions": [], "virtual_prune": False}
    if key == "full":
        prof["targets"] = ["/"] + detect_drive_mounts()
        prof["exclusions"] = list(FULL_EXCLUSIONS)
        prof["virtual_prune"] = True
    elif key == "home":
        prof["targets"] = [home]
        prof["exclusions"] = [os.path.join(home, ".cache"), os.path.join(home, ".local/share/Trash")]
    elif key == "quick":
        prof["targets"] = [xdg_downloads(home)]
    elif key == "selected":
        prof["targets"] = list(override_targets if override_targets is not None else cfg["selected_targets"])
    elif key == "custom":
        prof["targets"] = list(cfg["custom_profile"]["targets"])
        prof["exclusions"] = list(cfg["custom_profile"]["exclusions"])
        prof["virtual_prune"] = "/" in prof["targets"]
    return prof


def mounted_drives():
    """(mount point, filesystem, device) of real drives, without / and /boot."""
    out = []
    try:
        with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3 or parts[2] not in REAL_FS:
                    continue
                mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[1])
                if mp == "/" or mp == "/boot" or mp.startswith("/boot/"):
                    continue
                if mp not in [o[0] for o in out]:
                    out.append((mp, parts[2], parts[0]))
    except OSError:
        pass
    return out


def all_exclusions(prof, cfg):
    ex = list(prof["exclusions"]) + list(cfg["extra_exclusions"])
    if cfg["quarantine_dir"]:
        ex.append(cfg["quarantine_dir"])      # never rescan the quarantine
    seen, out = set(), []
    for e in ex:
        e = e.rstrip("/") or "/"
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out


def build_find_cmd(dirs, exclusions, virtual_prune):
    terms = []
    for e in exclusions:
        terms += ["-path", glob_escape(e), "-o"]
    if virtual_prune:
        for fs in VIRTUAL_FS:
            terms += ["-fstype", fs, "-o"]
    cmd = ["find"] + dirs
    if terms:
        cmd += ["("] + terms[:-1] + [")", "-prune", "-o"]
    return cmd + ["-type", "f", "-print0"]


class PartWriter:
    """Writes the file list as chunk files (clamd) or N round-robin parts (clamscan)."""

    def __init__(self, workdir, prefix, nparts=0, chunk=CHUNK_FILES):
        self.workdir, self.prefix, self.nparts, self.chunk = workdir, prefix, nparts, chunk
        self.paths, self.count, self.skipped = [], 0, 0
        self._fh = None
        self._fhs = []
        for i in range(nparts):
            p = os.path.join(workdir, f"{prefix}.{i:03d}")
            self.paths.append(p)
            self._fhs.append(open(p, "wb"))

    def add(self, raw):
        if not raw:
            return
        if b"\n" in raw:                        # --file-list is newline based
            self.skipped += 1
            return
        if self.nparts:
            self._fhs[self.count % self.nparts].write(raw + b"\n")
        else:
            if self.count % self.chunk == 0:
                if self._fh:
                    self._fh.close()
                p = os.path.join(self.workdir, f"{self.prefix}.{len(self.paths):05d}")
                self.paths.append(p)
                self._fh = open(p, "wb")
            self._fh.write(raw + b"\n")
        self.count += 1

    def close(self):
        if self._fh:
            self._fh.close()
        for fh in self._fhs:
            fh.close()
        if self.nparts:                         # drop parts that stayed empty
            self.paths = [p for p in self.paths if os.path.getsize(p) > 0]


def resplit_tail(workdir, paths, jobs, small=10):
    """Re-cuts the last chunks into very small ones, so the final files are spread over all workers
    instead of leaving a few workers busy with 150-file chunks while the rest sit idle."""
    keep = max(0, len(paths) - jobs * 3)
    tail, out = paths[keep:], paths[:keep]
    n = 0
    for p in tail:
        with open(p, "rb") as fh:
            lines = fh.read().splitlines()
        os.unlink(p)
        for i in range(0, len(lines), small):
            q = os.path.join(workdir, f"tail.{n:06d}")
            n += 1
            with open(q, "wb") as fh:
                fh.write(b"\n".join(lines[i:i + small]) + b"\n")
            out.append(q)
    return out


def repartition(workdir, paths, nparts):
    """Turns the chunk files into nparts round-robin parts (one per clamscan process)."""
    nparts = max(1, nparts)
    outs = [os.path.join(workdir, f"part.{i:03d}") for i in range(nparts)]
    fhs = [open(p, "wb") for p in outs]
    n = 0
    try:
        for p in paths:
            with open(p, "rb") as fh:
                for line in fh:
                    fhs[n % nparts].write(line)
                    n += 1
            os.unlink(p)
    finally:
        for fh in fhs:
            fh.close()
    return [p for p in outs if os.path.getsize(p) > 0]


class SleepInhibitor:
    """Blocks suspend (not screen blanking) with a logind 'sleep' inhibitor while a scan runs.
    The holder process exits by itself if this program dies, so a crash cannot block sleep forever."""

    def __init__(self):
        self.proc = None

    def start(self, why="Antivirus scan in progress"):
        exe = which("systemd-inhibit")
        if self.proc or not exe:
            return bool(self.proc)
        try:
            self.proc = subprocess.Popen(
                [exe, "--what=sleep", "--who=ClamAV Suite", f"--why={why}", "--mode=block",
                 "tail", f"--pid={os.getpid()}", "-f", "/dev/null"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
        except OSError:
            self.proc = None
        return bool(self.proc)

    def stop(self):
        proc, self.proc = self.proc, None
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass


def iter_nul(stream, cancel_event):
    buf = b""
    while not cancel_event.is_set():
        block = stream.read1(1 << 16)
        if not block:
            break
        buf += block
        *items, buf = buf.split(b"\0")
        for item in items:
            yield item
    if buf and not cancel_event.is_set():
        yield buf


def build_file_list(priv, targets, exclusions, virtual_prune, workdir, prefix, nparts, cancel_event,
                    progress=None):
    """Lists every regular file under the targets (as root) into chunk/part files in workdir."""
    writer = PartWriter(workdir, prefix, nparts)
    dirs = []
    for t in targets:
        if os.path.isfile(t):
            writer.add(os.fsencode(t))
        elif t:
            dirs.append(t)
    if dirs:
        proc = priv.popen(build_find_cmd(dirs, exclusions, virtual_prune))
        try:
            for item in iter_nul(proc.stdout, cancel_event):
                writer.add(item)
                if progress and writer.count % 5000 == 0:
                    progress(writer.count)
        finally:
            try:
                proc.stdout.close()           # find dies of SIGPIPE on its next write
            except OSError:
                pass
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
    writer.close()
    return writer


def classify_missing(priv, paths, workdir):
    """Splits unscanned paths into (vanished, still_there) using a root-side existence test.
    vanished maps each missing path to its nearest existing parent folder."""
    if not paths:
        return {}, set()
    listfile = os.path.join(workdir, "missing.list")
    with open(listfile, "wb") as fh:
        for p in paths:
            fh.write(os.fsencode(p) + b"\n")
    script = ('while IFS= read -r f; do if [ -e "$f" ] || [ -L "$f" ]; then printf "E\\t%s\\n" "$f"; '
              'else d=$(dirname -- "$f"); while [ ! -d "$d" ] && [ "$d" != / ]; do d=$(dirname -- "$d"); done; '
              'printf "G\\t%s\\t%s\\n" "$f" "$d"; fi; done < "$1"')
    rc, out, _ = priv.run(["sh", "-c", script, "sh", listfile], timeout=300)
    gone, there = {}, set()
    for line in out.splitlines():
        if line.startswith("G\t"):
            _, rest = line.split("\t", 1)
            path, _, parent = rest.rpartition("\t")
            gone[path] = parent
        elif line.startswith("E\t"):
            there.add(line[2:])
    return gone, there


def rescan_parents(parents):
    """Collapse nested folders so every parent is scanned once."""
    keep = []
    for d in sorted({p for p in parents if p and p != "/"}, key=len):
        if not any(d == k or d.startswith(k.rstrip("/") + "/") for k in keep):
            keep.append(d)
    return keep


# ----------------------------------------------------------------------------------------------
# quarantine: root-only folder, files renamed and set to mode 000, index kept in the config dir
# ----------------------------------------------------------------------------------------------

def is_system_path(path):
    return path.startswith(SYSTEM_PREFIXES)


class Quarantine:
    def __init__(self, cfg, priv):
        self.cfg, self.priv = cfg, priv

    @property
    def ready(self):
        return bool(self.cfg["quarantine_dir"]) and bool(self.cfg["quarantine_ready"])

    def setup(self, directory):
        """Create the folder as root (mode 700). Returns (ok, message)."""
        directory = os.path.abspath(os.path.expanduser(directory))
        if directory in ("/", "/home", "/usr", "/etc", "/var", "/boot", self.cfg["user_home"]):
            return False, "Pick a dedicated folder, not a system folder or your home folder."
        script = ('mkdir -p -- "$1" && chmod 700 -- "$1" && (chown root:root -- "$1" 2>/dev/null || true) '
                  '&& [ -d "$1" ] && { par=$(dirname -- "$1"); case "$par" in "$2"/*) '
                  'chown "$(stat -c %u:%g -- "$2")" -- "$par" 2>/dev/null || true;; esac; true; }')
        rc, _, err = self.priv.run(["sh", "-c", script, "sh", directory, self.cfg["user_home"]], timeout=60)
        if rc != 0:
            return False, f"Could not create {directory}: {err.strip()}"
        self.cfg["quarantine_dir"] = directory
        self.cfg["quarantine_ready"] = True
        self.cfg.save()
        return True, f"Quarantine folder ready: {directory} (root only, mode 700)"

    def load(self):
        try:
            return json.loads(self.cfg.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def _save(self, entries):
        atomic_write(self.cfg.index_path, json.dumps(entries, indent=1))

    def quarantine(self, path, signature, profile_key=""):
        """Move one infected file into quarantine. Returns the index entry."""
        qid = uuid.uuid4().hex
        dst = os.path.join(self.cfg["quarantine_dir"], qid + ".quar")
        script = ('set -e; src="$1"; dst="$2"; [ -f "$src" ] || exit 3; '
                  'meta=$(stat -c "%u %g %a %s %Y" -- "$src"); sum=$(sha256sum -- "$src" | cut -d" " -f1); '
                  'mv -n -- "$src" "$dst"; [ -e "$dst" ] && [ ! -e "$src" ]; chmod 000 -- "$dst"; '
                  'echo "$meta $sum"')
        rc, out, err = self.priv.run(["sh", "-c", script, "sh", path, dst], timeout=600)
        if rc != 0:
            raise RuntimeError("file is gone" if rc == 3 else (err.strip() or f"mv failed (exit {rc})"))
        uid, gid, mode, size, mtime, digest = out.split()[-6:]
        entry = {"id": qid, "original_path": path, "file": dst, "signature": signature,
                 "detected_at": datetime.datetime.now().isoformat(timespec="seconds"),
                 "uid": int(uid), "gid": int(gid), "mode": mode, "size": int(size), "mtime": int(mtime),
                 "sha256": digest, "profile": profile_key}
        entries = self.load()
        entries.append(entry)
        self._save(entries)
        return entry

    def restore(self, qid):
        entries = self.load()
        entry = next((e for e in entries if e["id"] == qid), None)
        if not entry:
            raise RuntimeError("entry not found")
        script = ('set -e; src="$1"; dest="$2"; [ -f "$src" ] || exit 3; mkdir -p -- "$(dirname -- "$dest")"; '
                  'if [ -e "$dest" ]; then base="$dest"; i=1; dest="$base.restored"; '
                  'while [ -e "$dest" ]; do dest="$base.restored.$i"; i=$((i+1)); done; fi; '
                  'mv -n -- "$src" "$dest"; chmod "$3" -- "$dest"; chown "$4:$5" -- "$dest"; echo "$dest"')
        rc, out, err = self.priv.run(["sh", "-c", script, "sh", entry["file"], entry["original_path"],
                                      entry["mode"], str(entry["uid"]), str(entry["gid"])], timeout=600)
        if rc != 0:
            raise RuntimeError("quarantined file is missing" if rc == 3 else err.strip() or f"exit {rc}")
        self._save([e for e in entries if e["id"] != qid])
        return out.strip().splitlines()[-1]

    def delete(self, qid):
        entries = self.load()
        entry = next((e for e in entries if e["id"] == qid), None)
        if not entry:
            raise RuntimeError("entry not found")
        rc, _, err = self.priv.run(["rm", "-f", "--", entry["file"]], timeout=120)
        if rc != 0:
            raise RuntimeError(err.strip() or f"rm failed (exit {rc})")
        self._save([e for e in entries if e["id"] != qid])


def ignore_signature(priv, signature, daemon):
    """Append a signature name to local.ign2 so ClamAV stops reporting it (false positives)."""
    name = signature[:-len(".UNOFFICIAL")] if signature.endswith(".UNOFFICIAL") else signature
    dbdir = database_dir(priv)
    target = os.path.join(dbdir, "local.ign2")
    script = 'grep -qxF -- "$1" "$2" 2>/dev/null || printf "%s\\n" "$1" >> "$2"'
    rc, _, err = priv.run(["sh", "-c", script, "sh", name, target], timeout=30)
    if rc != 0:
        return False, err.strip() or f"could not write {target}"
    if daemon.service and daemon.is_active():
        daemon.reload_signatures()
    return True, f"Added {name} to {target}"


# ----------------------------------------------------------------------------------------------
# the scan engine
# ----------------------------------------------------------------------------------------------

RE_OK = re.compile(r"^(.*): (OK|Empty file)$")
RE_FOUND = re.compile(r"^(.*): (\S+) FOUND$")
RE_NOREPLY = re.compile(r"^(.*): no reply from clamd$")
RE_CANT_ERR = re.compile(r"^ERROR: Can't access file (.*)$")
RE_CANT_WARN = re.compile(r"^WARNING: (.*): Can't access file$")
RE_NOSUCH = re.compile(r"^(.*): No such file or directory$")
RE_PATH_ERR = re.compile(r"^(/.*): (.+) ERROR$")
RE_LIB = re.compile(r"^(LibClamAV (Warning|Error)|WARNING:|ERROR:)")


@dataclass
class Detection:
    path: str
    signature: str
    status: str = "detected"      # detected | quarantined | review | failed
    note: str = ""
    qid: str = ""


def cpu_threads():
    return os.cpu_count() or 1            # logical CPUs = hardware threads


def auto_jobs():
    return max(1, int(round(cpu_threads() * 0.8)))


def mem_available_mb():
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 4096


class ScanEngine:
    def __init__(self, cfg, priv, profile, mode, jobs=0, update_first=True, auto_quarantine=True,
                 is_rescan=False):
        self.cfg, self.priv, self.profile = cfg, priv, profile
        self.mode = mode
        self.jobs = min(int(jobs), cpu_threads()) if jobs else auto_jobs()
        self.update_first, self.auto_quarantine, self.is_rescan = update_first, auto_quarantine, is_rescan
        self.daemon = Daemon(priv)
        self.quarantine = Quarantine(cfg, priv)
        self.lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.logq = queue.Queue()
        self.phase = "Starting"
        self.total = 0
        self.scanned = 0
        self.recent = ""
        self.detections = []
        self.warn_count = 0
        self.warn_samples = []
        self.other_samples = []
        self.problems = {"clamd": {}, "clamscan": {}}
        self.workdir = None
        self.pattern = None
        self.start_time = None
        self.end_time = None
        self.finished = False
        self.error = None
        self.result = None
        self.we_started_daemon = False
        self.was_enabled = False
        self.update_ok = None
        self.live = ""
        self.hold_sleep_lock = True      # the GUI turns this off when KDE already holds a sleep block
        self.thread = None

    # ---- plumbing -------------------------------------------------------------------------
    def log(self, msg):
        self.logq.put(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def start(self):
        self.thread = threading.Thread(target=self._main, daemon=True)
        self.thread.start()

    def cancel(self):
        self.cancel_event.set()
        self._kill_workers()

    def _kill_workers(self):
        if self.pattern:
            self.priv.run(["pkill", "-TERM", "-f", self.pattern], timeout=20)

    def snapshot(self):
        with self.lock:
            return {"phase": self.phase, "total": self.total, "scanned": self.scanned, "recent": self.recent,
                    "detections": list(self.detections), "warnings": self.warn_count,
                    "elapsed": (self.end_time or time.time()) - (self.start_time or time.time()),
                    "finished": self.finished, "live": self.live}

    def _set_phase(self, text):
        with self.lock:
            self.phase = text
        self.log(text)

    def _emit_stream(self, kind, text):
        with self.lock:
            self.live = text if kind == "live" else ""
        if kind == "line":
            self.logq.put(text)

    # ---- output parsing ---------------------------------------------------------------------
    def _handle(self, line, engine):
        m = RE_OK.match(line)
        if m:
            with self.lock:
                self.scanned += 1
                self.recent = m.group(1)
            return
        m = RE_FOUND.match(line)
        if m:
            with self.lock:
                self.scanned += 1
                self.recent = m.group(1)
                self.detections.append(Detection(m.group(1), m.group(2)))
            self.log(f"DETECTED: {m.group(1)}: {m.group(2)}")
            return
        for rx in (RE_NOREPLY, RE_CANT_ERR, RE_CANT_WARN, RE_NOSUCH):
            m = rx.match(line)
            if m:
                with self.lock:
                    self.problems[engine].setdefault(m.group(1), line)
                return
        m = RE_PATH_ERR.match(line)
        if m:
            with self.lock:
                self.problems[engine].setdefault(m.group(1), line)
            return
        if RE_LIB.match(line):
            with self.lock:
                self.warn_count += 1
                if len(self.warn_samples) < 50:
                    self.warn_samples.append(line)
            return
        if line.strip():
            with self.lock:
                if len(self.other_samples) < 50:
                    self.other_samples.append(line)

    def _worker(self, work, make_argv, engine):
        while not self.cancel_event.is_set():
            try:
                chunk = work.get_nowait()
            except queue.Empty:
                return
            proc = self.priv.popen(make_argv(chunk))
            for raw in iter(proc.stdout.readline, b""):
                self._handle(raw.decode(errors="surrogateescape").rstrip("\n"), engine)
            proc.wait()

    def _run_workers(self, parts, make_argv, engine, jobs):
        work = queue.Queue()
        for p in parts:
            work.put(p)
        threads = [threading.Thread(target=self._worker, args=(work, make_argv, engine), daemon=True)
                   for _ in range(max(1, min(jobs, len(parts))))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    # ---- main flow ----------------------------------------------------------------------------
    def _main(self):
        self.start_time = time.time()
        self.sleep_lock = SleepInhibitor()
        if self.hold_sleep_lock:
            self.sleep_lock.start()
        try:
            self._run()
        except Exception:                                    # noqa: BLE001 - shown to the user
            self.error = traceback.format_exc()
            self.log("ERROR: " + self.error.strip().splitlines()[-1])
        finally:
            try:
                self._stop_daemon_if_ours()
                if self.workdir:
                    shutil.rmtree(self.workdir, ignore_errors=True)
            finally:
                self.sleep_lock.stop()
                self.end_time = time.time()
                try:
                    self._finalize()
                finally:
                    with self.lock:
                        self.finished = True
                        self.phase = "Cancelled" if self.cancel_event.is_set() else (
                            "Failed" if self.error else "Finished")

    def _stop_daemon_if_ours(self):
        if self.we_started_daemon and not self.was_enabled and not self.cfg["keep_clamd_running"]:
            self.log("Stopping clamd (this scan started it)...")
            self.daemon.stop()
        self.we_started_daemon = False

    def _prepare_daemon(self):
        d = self.daemon
        if not d.service:
            self.log("clamd is not installed.")
            return False
        self.was_enabled = d.is_enabled()
        if d.is_active():
            self._set_phase("Reloading clamd signatures")
            d.reload_signatures()
        else:
            self._set_phase("Starting clamd (loads the signatures, can take a minute)")
            d.start()
            self.we_started_daemon = True
        ok, last = d.wait_ready(self.cancel_event)
        if not ok and not self.cancel_event.is_set():
            self.log(f"clamd did not answer: {last}")
        return ok

    def _run(self):
        prof = self.profile
        self.workdir = tempfile.mkdtemp(prefix="clamsuite.")
        suffix = os.path.basename(self.workdir)[len("clamsuite."):]
        self.pattern = "clamsuite\\." + suffix[:-1] + "[" + suffix[-1] + "]"
        clamscan = which("clamscan") or "clamscan"
        clamdscan = which("clamdscan") or "clamdscan"

        # The file list comes first, so nothing ClamAV-related (freshclam, clamd) runs before it exists.
        self._set_phase("Building file list")
        writer = build_file_list(self.priv, prof["targets"], all_exclusions(prof, self.cfg),
                                 prof["virtual_prune"], self.workdir, "list",
                                 0, self.cancel_event,
                                 progress=lambda n: self._set_total(n))
        with self.lock:
            self.total = writer.count
        self.skipped_newline = writer.skipped
        self.log(f"File list: {writer.count} files" + (f" ({writer.skipped} skipped: newline in name)"
                                                       if writer.skipped else ""))
        if self.cancel_event.is_set():
            return
        if writer.count == 0:
            raise RuntimeError("The profile matched no files.")

        if self.update_first:
            self._set_phase("Updating signatures (freshclam)")
            rc = stream_command(self.priv, [which("freshclam") or "freshclam"], self._emit_stream,
                                self.cancel_event)
            with self.lock:
                self.live = ""
            self.update_ok = (rc == 0)
            if self.cancel_event.is_set():
                return
            if not self.update_ok:
                self.log("Signature update failed or was skipped; using the existing database.")
        if self.cancel_event.is_set():
            return

        mode = self.mode
        if mode in ("combined", "clamd"):
            if not self._prepare_daemon():
                if self.cancel_event.is_set():
                    return
                if mode == "clamd":
                    raise RuntimeError("clamd is not available (see the Setup tab)")
                self.log("clamd unavailable - falling back to clamscan for every file.")
                mode = "clamscan"
        self.effective_mode = mode
        if self.cancel_event.is_set():
            return

        jobs = self.jobs
        scan_jobs = max(1, min(jobs, mem_available_mb() // CLAMSCAN_MB_PER_WORKER))
        clamd_jobs = max(1, min(jobs, self.daemon.max_threads())) if mode != "clamscan" else 0


        if mode == "clamscan":                       # clamscan needs one fixed share per process
            writer.paths = repartition(self.workdir, writer.paths, scan_jobs)

        scan_cmd = lambda chunk: ["stdbuf", "-oL", clamscan, "--bytecode-timeout=60000", "--no-summary",
                                  f"--file-list={chunk}"]
        if mode == "clamscan":
            self.log(f"clamscan with {len(writer.paths)} workers (each loads its own signatures: ~10-60 s start)")
            self._set_phase("Scanning with clamscan")
            self._run_workers(writer.paths, scan_cmd, "clamscan", len(writer.paths))
        else:
            self._set_phase(f"Scanning with clamd ({clamd_jobs} workers)")
            writer.paths = resplit_tail(self.workdir, writer.paths, clamd_jobs)
            clamd_cmd = lambda chunk: ["stdbuf", "-oL", clamdscan, "-c", self.daemon.conf, "--fdpass",
                                       "--no-summary", f"--file-list={chunk}"]
            self._run_workers(writer.paths, clamd_cmd, "clamd", clamd_jobs)
            self._stop_daemon_if_ours()
            if mode == "combined" and not self.cancel_event.is_set():
                retry = list(self.problems["clamd"])
                self.log(f"clamd could not read {len(retry)} file(s).")
                if retry:
                    self._set_phase(f"Retrying {len(retry)} file(s) with clamscan")
                    rw = PartWriter(self.workdir, "retry", max(1, min(scan_jobs, len(retry))))
                    for p in retry:
                        rw.add(os.fsencode(p))
                    rw.close()
                    self._run_workers(rw.paths, scan_cmd, "clamscan", len(rw.paths))

    def _set_total(self, n):
        with self.lock:
            self.total = n

    # ---- results -------------------------------------------------------------------------------
    def _finalize(self):
        cancelled = self.cancel_event.is_set()
        mode = getattr(self, "effective_mode", self.mode)
        unscanned = {}
        if not cancelled and not self.error:
            unscanned = dict(self.problems["clamd"] if mode == "clamd" else self.problems["clamscan"])
        workdir = self.workdir or tempfile.mkdtemp(prefix="clamsuite.")
        os.makedirs(workdir, exist_ok=True)
        gone, there = classify_missing(self.priv, list(unscanned), workdir) if unscanned else ({}, set())
        shutil.rmtree(workdir, ignore_errors=True)
        unreadable = sorted(there | (set(unscanned) - set(gone) - there))

        if self.auto_quarantine and not cancelled and self.detections:
            self._quarantine_detections()

        quarantined = sum(1 for d in self.detections if d.status == "quarantined")
        accounted = self.scanned + len(unscanned)
        unaccounted = 0 if cancelled or self.error else max(0, self.total - accounted)
        threats = len(self.detections)
        code = 1 if threats else (2 if (gone or unreadable or unaccounted or self.error) else 0)
        self.result = {
            "profile": self.profile["name"], "mode": mode, "total": self.total, "scanned": self.scanned,
            "detections": threats, "quarantined": quarantined, "gone": gone, "unreadable": unreadable,
            "unaccounted": unaccounted, "cancelled": cancelled, "error": self.error,
            "elapsed": (self.end_time or time.time()) - (self.start_time or time.time()),
            "rescan_parents": rescan_parents(gone.values()), "exit_code": code, "update_ok": self.update_ok,
        }
        self.result["log_path"] = self._write_log()

    def _quarantine_detections(self):
        q = self.quarantine
        if not q.ready:
            for d in self.detections:
                d.status, d.note = "failed", "quarantine folder is not set up"
            self.log("Quarantine folder is not set up - detections were left in place.")
            return
        self._set_phase("Quarantining detections")
        for d in self.detections:
            if is_system_path(d.path):
                d.status, d.note = "review", "system path - review before quarantining"
                continue
            try:
                entry = q.quarantine(d.path, d.signature, self.profile["key"])
                d.status, d.qid = "quarantined", entry["id"]
                self.log(f"Quarantined: {d.path}")
            except Exception as exc:                          # noqa: BLE001
                d.status, d.note = "failed", str(exc)
                self.log(f"Could not quarantine {d.path}: {exc}")

    def _write_log(self):
        r = self.result
        path = os.path.join(self.cfg["log_dir"], f"clamsuite_{stamp()}.log")
        lines = [
            f"ClamAV Suite scan log - {datetime.datetime.now():%Y-%m-%d %H:%M:%S}",
            f"Database: {database_version()}",
            f"Profile: {r['profile']} | Engine: {r['mode']} | Workers: {self.jobs}",
            f"Targets: {', '.join(self.profile['targets']) or '-'}",
            f"Exclusions: {', '.join(all_exclusions(self.profile, self.cfg)) or '-'}",
            f"Files in list: {r['total']} | Scanned: {r['scanned']} | Detections: {r['detections']} | "
            f"Quarantined: {r['quarantined']}",
            f"Vanished during scan: {len(r['gone'])} | Unreadable: {len(r['unreadable'])} | "
            f"Unaccounted: {r['unaccounted']}",
            f"Signature update: {'OK' if self.update_ok else ('skipped' if self.update_ok is None else 'FAILED')}",
            f"Elapsed: {hms(r['elapsed'])}",
        ]
        if r["cancelled"]:
            lines.append("NOTE: scan was cancelled before it finished")
        if r["error"]:
            lines += ["", "--- error ---", r["error"].strip()]
        if self.detections:
            lines += ["", "--- detections ---"]
            for d in self.detections:
                extra = f" [{d.status}{': ' + d.note if d.note else ''}]"
                lines.append(f"{d.path}: {d.signature} FOUND{extra}")
        if r["gone"]:
            lines += ["", "--- files that vanished during the scan (deleted or renamed) ---"] + sorted(r["gone"])
        if r["unreadable"]:
            lines += ["", "--- files that exist but could not be scanned ---"] + r["unreadable"]
        if self.warn_samples:
            lines += ["", f"--- scanner warnings ({self.warn_count} total, first {len(self.warn_samples)}) ---"]
            lines += self.warn_samples
        try:
            Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
            if os.geteuid() == 0:
                st = os.stat(self.cfg["log_dir"])
                os.chown(path, st.st_uid, st.st_gid)
        except OSError as exc:
            self.log(f"Could not write the log: {exc}")
            return ""
        return path


def summarize(result):
    """Plain-text summary used by the GUI dialog and the headless output."""
    r = result
    if r["cancelled"]:
        head = "Scan cancelled"
    elif r["error"]:
        head = "Scan failed"
    elif r["detections"]:
        head = f"THREATS FOUND: {r['detections']}"
    elif r["gone"] or r["unreadable"] or r["unaccounted"]:
        head = "Finished - no threats, but some files were not scanned"
    else:
        head = "Scan complete - no threats found"
    lines = [head, f"Profile: {r['profile']}  |  Engine: {r['mode']}",
             f"Files scanned: {r['scanned']} of {r['total']}  |  Time: {hms(r['elapsed'])}"]
    if r["detections"]:
        lines.append(f"Quarantined: {r['quarantined']} of {r['detections']}")
    if r["gone"]:
        lines.append(f"Vanished during the scan (deleted/renamed): {len(r['gone'])}")
    if r["unreadable"]:
        lines.append(f"Exist but could not be scanned: {len(r['unreadable'])}")
    if r["unaccounted"]:
        lines.append(f"Not accounted for (scanner stopped early?): {r['unaccounted']}")
    if r["log_path"]:
        lines.append(f"Log: {r['log_path']}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------------------------
# scheduled scans: a systemd timer that runs this script headless as root
# ----------------------------------------------------------------------------------------------

def unit_quote(text):
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def build_units(cfg, script=None):
    sch = cfg["schedule"]
    py = which("python3") or sys.executable
    cmd = (f"{unit_quote(py)} {unit_quote(script or SCRIPT_PATH)} --headless --profile {sch['profile']} "
           f"--engine {sch['engine']} --config {unit_quote(cfg.path)}")
    service = (f"[Unit]\nDescription=ClamAV Suite scheduled scan ({sch['profile']})\n\n[Service]\n"
               f"Type=oneshot\nNice=10\nIOSchedulingClass=idle\nEnvironment=PYTHONUNBUFFERED=1\n"
               f"ExecStart={cmd}\n"
               f"SuccessExitStatus=1 2\n")
    if sch["freq"] == "weekly":
        calendar = f"{sch['weekday']} *-*-* {sch['time']}:00"
    else:
        calendar = f"*-*-* {sch['time']}:00"
    timer = (f"[Unit]\nDescription=ClamAV Suite scheduled scan timer\n\n[Timer]\nOnCalendar={calendar}\n"
             f"Persistent=true\nRandomizedDelaySec=120\n\n[Install]\nWantedBy=timers.target\n")
    return service, timer


def apply_schedule(priv, cfg):
    sch = cfg["schedule"]
    if sch["profile"] == "selected":
        return False, "Pick a fixed profile for scheduled scans (not 'Selected files')."
    script = sch.get("script") or SCRIPT_PATH
    if sch.get("install_copy"):
        rc, _, err = priv.run(["install", "-D", "-m", "755", "-o", "root", "-g", "root", SCRIPT_PATH, ROOT_COPY],
                              timeout=30)
        if rc != 0:
            return False, f"Could not install the root-owned copy: {err.strip()}"
        script = ROOT_COPY
    elif script.startswith(("/tmp/", "/var/tmp/")):
        return False, "Move this script to a permanent folder first (or install the root-owned copy)."
    elif not os.path.isfile(script):
        return False, f"Script not found: {script}"
    service, timer = build_units(cfg, script)
    for text, name in ((service, f"{UNIT}.service"), (timer, f"{UNIT}.timer")):
        ok, err = install_file_priv(priv, text, f"/etc/systemd/system/{name}")
        if not ok:
            return False, f"Could not write {name}: {err}"
    for argv in (["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", f"{UNIT}.timer"]):
        rc, _, err = priv.run(argv, timeout=60)
        if rc != 0:
            return False, err.strip() or f"{' '.join(argv)} failed"
    sch["enabled"] = True
    cfg.save()
    return True, "Scheduled scan enabled."


def remove_schedule(priv, cfg):
    priv.run(["systemctl", "disable", "--now", f"{UNIT}.timer"], timeout=60)
    priv.run(["rm", "-f", f"/etc/systemd/system/{UNIT}.timer", f"/etc/systemd/system/{UNIT}.service"], timeout=30)
    priv.run(["systemctl", "daemon-reload"], timeout=60)
    cfg["schedule"]["enabled"] = False
    cfg.save()
    return True, "Scheduled scan removed."


def schedule_status():
    if run_plain(["systemctl", "is-enabled", f"{UNIT}.timer"])[1].strip() != "enabled":
        return "Not scheduled"
    active = run_plain(["systemctl", "is-active", f"{UNIT}.timer"])[1].strip()
    nxt = run_plain(["systemctl", "show", f"{UNIT}.timer", "-p", "NextElapseUSecRealtime", "--value"])[1].strip()
    return f"Enabled ({active})" + (f" - next run: {nxt}" if nxt else "")


# ----------------------------------------------------------------------------------------------
# headless mode (used by the systemd timer)
# ----------------------------------------------------------------------------------------------

def notify_owner(cfg, title, body):
    if os.geteuid() != 0 or not which("notify-send") or not which("runuser"):
        return
    try:
        st = os.stat(cfg.path)
        user = pwd.getpwuid(st.st_uid).pw_name
        bus = f"unix:path=/run/user/{st.st_uid}/bus"
        subprocess.run(["runuser", "-u", user, "--", "env", f"DBUS_SESSION_BUS_ADDRESS={bus}",
                        "notify-send", "-i", "security-medium", title, body], timeout=15,
                       capture_output=True)
    except (OSError, KeyError, subprocess.SubprocessError):
        pass


def run_headless(args):
    cfg = Config(args.config)
    priv = Priv()
    if not priv.ready:
        print("Headless mode needs root (run it with sudo or from the systemd timer).", file=sys.stderr)
        return 3
    if args.profile not in PROFILE_ORDER or args.profile == "selected":
        print(f"Unknown or unsupported profile: {args.profile}", file=sys.stderr)
        return 3
    prof = resolve_profile(args.profile, cfg)
    prof["exclusions"] = list(prof["exclusions"]) + list(cfg["schedule"].get("exclusions", []))
    engine = ScanEngine(cfg, priv, prof, args.engine, jobs=args.jobs or cfg["jobs"],
                        update_first=not args.no_update and cfg["update_before_scan"],
                        auto_quarantine=not args.no_quarantine and cfg["auto_quarantine"])
    if engine.auto_quarantine and not engine.quarantine.ready:
        ok, msg = engine.quarantine.setup(cfg["quarantine_dir"] or default_quarantine_dir(cfg["user_home"]))
        print(msg, flush=True)
    import signal
    signal.signal(signal.SIGTERM, lambda *_: engine.cancel())
    signal.signal(signal.SIGINT, lambda *_: engine.cancel())
    engine.start()
    last_progress = 0
    while not engine.finished:
        try:
            while True:
                print(engine.logq.get(timeout=1), flush=True)
        except queue.Empty:
            pass
        if time.time() - last_progress > 60:
            snap = engine.snapshot()
            print(f"  ... {snap['scanned']}/{snap['total']} files, {len(snap['detections'])} detections", flush=True)
            last_progress = time.time()
    while not engine.logq.empty():
        print(engine.logq.get_nowait(), flush=True)
    result = engine.result
    print(summarize(result), flush=True)
    if result["detections"]:
        notify_owner(cfg, "ClamAV Suite: threats found",
                     f"{result['detections']} detection(s), {result['quarantined']} quarantined. See {result['log_path']}")
    return result["exit_code"]


# ----------------------------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------------------------

if HAVE_QT:
    Qt = QtCore.Qt
    W = QtWidgets
    SB = W.QMessageBox.StandardButton

    class FuncThread(QtCore.QThread):
        done = QtCore.pyqtSignal(object, object)

        def __init__(self, fn, parent=None):
            super().__init__(parent)
            self.fn = fn

        def run(self):
            try:
                self.done.emit(self.fn(), None)
            except Exception as exc:                       # noqa: BLE001 - reported to the user
                self.done.emit(None, exc)

    class ListEditDialog(W.QDialog):
        """Edit the targets and exclusions of the custom profile (one path per line)."""

        def __init__(self, targets, exclusions, parent=None):
            super().__init__(parent)
            self.setWindowTitle("Edit Custom profile")
            self.resize(560, 420)
            lay = W.QVBoxLayout(self)
            lay.addWidget(W.QLabel("Scan targets (one path per line):"))
            self.t_edit = W.QPlainTextEdit("\n".join(targets))
            lay.addWidget(self.t_edit)
            lay.addWidget(W.QLabel("Exclusions (one path per line; everything below it is skipped):"))
            self.e_edit = W.QPlainTextEdit("\n".join(exclusions))
            lay.addWidget(self.e_edit)
            bb = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Save | W.QDialogButtonBox.StandardButton.Cancel)
            bb.accepted.connect(self.accept)
            bb.rejected.connect(self.reject)
            lay.addWidget(bb)

        def values(self):
            clean = lambda edit: [l.strip() for l in edit.toPlainText().splitlines() if l.strip()]
            return clean(self.t_edit), clean(self.e_edit)

    def copy_text_of(view, everything=False):
        if isinstance(view, W.QTableWidget):
            rows = range(view.rowCount()) if everything else sorted({i.row() for i in view.selectedIndexes()})
            return "\n".join("\t".join((view.item(r, c).text() if view.item(r, c) else "")
                                        for c in range(view.columnCount())) for r in rows)
        items = [view.item(i) for i in range(view.count())] if everything else view.selectedItems()
        return "\n".join(i.text() for i in items)

    def install_copy(view):
        """Ctrl+C and a right-click menu to copy the selected rows (or everything)."""
        def copy(everything=False):
            text = copy_text_of(view, everything)
            if text:
                QtWidgets.QApplication.clipboard().setText(text)

        sc = QtGui.QShortcut(QtGui.QKeySequence.StandardKey.Copy, view)
        sc.setContext(Qt.ShortcutContext.WidgetShortcut)
        sc.activated.connect(lambda: copy(False))
        view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

        def menu(pos):
            m = W.QMenu(view)
            m.addAction("Copy selected").triggered.connect(lambda: copy(False))
            m.addAction("Copy all").triggered.connect(lambda: copy(True))
            m.addAction("Select all").triggered.connect(view.selectAll)
            m.exec(view.viewport().mapToGlobal(pos))
        view.customContextMenuRequested.connect(menu)

    def make_selectable(root):
        for lab in root.findChildren(W.QLabel):
            if lab.text() and lab.pixmap().isNull():
                lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                            | Qt.TextInteractionFlag.LinksAccessibleByMouse)

    class SelectableBoxes(QtCore.QObject):
        """Makes the text of every message box selectable."""
        def eventFilter(self, obj, event):
            try:
                if event.type() == QtCore.QEvent.Type.Show and isinstance(obj, W.QMessageBox):
                    make_selectable(obj)
            except Exception:                    # noqa: BLE001 - e.g. while the application shuts down
                pass
            return False

    class DragHandle(W.QWidget):
        def __init__(self, pane):
            super().__init__()
            self.pane = pane
            self._drag = None
            self.setFixedHeight(10)
            self.setCursor(Qt.CursorShape.SizeVerCursor)
            self.setToolTip("Drag to change the height. Double-click to reset.")

        def paintEvent(self, _event):
            p = QtGui.QPainter(self)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self.palette().color(QtGui.QPalette.ColorRole.Mid))
            cx, cy = self.width() // 2, self.height() // 2
            for dx in (-16, -8, 0, 8, 16):
                p.drawEllipse(QtCore.QPoint(cx + dx, cy), 1, 1)
            p.end()

        def mousePressEvent(self, ev):
            if ev.button() == Qt.MouseButton.LeftButton:
                self._drag = (ev.globalPosition().y(), self.pane.inner.height())

        def mouseMoveEvent(self, ev):
            if self._drag:
                self.pane.set_height(int(self._drag[1] + ev.globalPosition().y() - self._drag[0]))

        def mouseReleaseEvent(self, _ev):
            self._drag = None

        def mouseDoubleClickEvent(self, _ev):
            self.pane.reset_height()

    class PopOut(W.QWidget):
        """A separate window for one view: resizable, maximisable, full screen with F11."""
        closed = QtCore.pyqtSignal()

        def __init__(self, title):
            super().__init__(None, Qt.WindowType.Window)
            self.setWindowTitle(f"{title} - ClamAV Suite")
            self.resize(980, 620)
            lay = W.QVBoxLayout(self)
            self.body = W.QVBoxLayout()
            lay.addLayout(self.body, 1)
            row = W.QHBoxLayout()
            self.btn_full = W.QPushButton("Full screen (F11)")
            btn_close = W.QPushButton("Close")
            row.addStretch(1)
            row.addWidget(self.btn_full)
            row.addWidget(btn_close)
            lay.addLayout(row)
            self.btn_full.clicked.connect(self.toggle_full)
            btn_close.clicked.connect(self.close)
            QtGui.QShortcut(QtGui.QKeySequence("F11"), self).activated.connect(self.toggle_full)
            QtGui.QShortcut(QtGui.QKeySequence("Esc"), self).activated.connect(self.on_escape)

        def toggle_full(self):
            self.showNormal() if self.isFullScreen() else self.showFullScreen()

        def on_escape(self):
            self.showNormal() if self.isFullScreen() else self.close()

        def closeEvent(self, event):
            self.closed.emit()
            super().closeEvent(event)

    class Pane(W.QWidget):
        """A view with a drag handle (change its height) and a button that opens it in its own
        window (resizable, maximisable, full screen). The view stays live while popped out."""

        def __init__(self, inner, title, min_h=40):
            super().__init__()
            self.inner, self.title, self.min_h, self.win = inner, title, min_h, None
            self._orig = (inner.minimumHeight(), inner.maximumHeight())
            self._saved = self._orig
            self.lay = W.QVBoxLayout(self)
            self.lay.setContentsMargins(0, 0, 0, 0)
            self.lay.setSpacing(0)
            self.lay.addWidget(inner, 1)
            self.placeholder = W.QLabel(f"“{title}” is open in a separate window (close it to bring it back).")
            self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.placeholder.setMinimumHeight(40)
            self.placeholder.hide()
            self.lay.addWidget(self.placeholder)
            bar = W.QHBoxLayout()
            bar.setContentsMargins(0, 0, 0, 0)
            self.handle = DragHandle(self)
            self.btn = W.QToolButton()
            self.btn.setAutoRaise(True)
            self.btn.setIcon(self.style().standardIcon(W.QStyle.StandardPixmap.SP_TitleBarMaxButton))
            self.btn.setToolTip("Open in a separate window (resizable, can be maximised or shown full screen)")
            bar.addWidget(self.handle, 1)
            bar.addWidget(self.btn)
            self.lay.addLayout(bar)
            self.btn.clicked.connect(self.pop_out)

        def set_height(self, h):
            h = max(self.min_h, min(int(h), 4000))
            self.inner.setMinimumHeight(h)
            self.inner.setMaximumHeight(h)

        def reset_height(self):
            self.inner.setMinimumHeight(self._orig[0])
            self.inner.setMaximumHeight(self._orig[1])

        def pop_out(self):
            if self.win:
                self.win.raise_()
                self.win.activateWindow()
                return
            self.win = PopOut(self.title)
            self._saved = (self.inner.minimumHeight(), self.inner.maximumHeight())
            self.lay.removeWidget(self.inner)
            self.inner.setMinimumHeight(0)
            self.inner.setMaximumHeight(16777215)
            self.win.body.addWidget(self.inner)
            self.inner.show()
            self.placeholder.show()
            self.win.closed.connect(self.pop_in)
            self.win.show()

        def pop_in(self):
            win, self.win = self.win, None
            if not win:
                return
            win.body.removeWidget(self.inner)
            self.lay.insertWidget(0, self.inner, 1)
            self.inner.setMinimumHeight(self._saved[0])
            self.inner.setMaximumHeight(self._saved[1])
            self.inner.show()
            self.placeholder.hide()
            win.deleteLater()

    def make_table(headers, stretch_col=0):
        table = W.QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(W.QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(W.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(stretch_col, W.QHeaderView.ResizeMode.Stretch)
        install_copy(table)
        return table

    def set_row(table, row, values):
        for col, text in enumerate(values):
            item = W.QTableWidgetItem(str(text))
            item.setToolTip(str(text))
            table.setItem(row, col, item)

    def selected_rows(table):
        return sorted({i.row() for i in table.selectedIndexes()})

    def scrollable(page):
        """Pages scroll instead of squeezing their widgets when the window is small."""
        sa = W.QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(W.QFrame.Shape.NoFrame)
        sa.setWidget(page)
        return sa

    class SessionSleepGuard:
        """Tells KDE's power manager (the same way Discover does) not to suspend while a scan runs.
        Only suspend is blocked, so the screen can still blank. KDE drops the block by itself if
        this program exits."""
        SERVICE = "org.kde.Solid.PowerManagement"
        PATH = "/org/kde/Solid/PowerManagement/PolicyAgent"
        IFACE = "org.kde.Solid.PowerManagement.PolicyAgent"

        def __init__(self):
            self.cookie = None

        @staticmethod
        def _arg(value, kind):
            from PyQt6 import QtDBus
            return QtDBus.QDBusArgument(value, kind.value)

        def _call(self, method, args):
            from PyQt6 import QtDBus
            msg = QtDBus.QDBusMessage.createMethodCall(self.SERVICE, self.PATH, self.IFACE, method)
            msg.setArguments(args)
            return QtDBus.QDBusConnection.sessionBus().call(msg, QtDBus.QDBus.CallMode.Block, 3000)

        def start(self, reason):
            if self.cookie is not None:
                return True
            try:
                from PyQt6 import QtDBus
                T = QtCore.QMetaType.Type
                reply = self._call("AddInhibition", [self._arg(1, T.UInt),             # 1 = block suspend
                                                     self._arg("ClamAV Suite", T.QString),
                                                     self._arg(reason, T.QString)])
                if reply.type() == QtDBus.QDBusMessage.MessageType.ReplyMessage and reply.arguments():
                    self.cookie = int(reply.arguments()[0])
            except Exception:                                  # noqa: BLE001 - the logind lock still applies
                self.cookie = None
            return self.cookie is not None

        def stop(self):
            cookie, self.cookie = self.cookie, None
            if cookie is not None:
                try:
                    self._call("ReleaseInhibition", [self._arg(cookie, QtCore.QMetaType.Type.UInt)])
                except Exception:                              # noqa: BLE001
                    pass

    class ConsoleWindow(W.QWidget):
        """A separate, resizable window that shows everything the tool does, like a terminal."""
        cancel_requested = QtCore.pyqtSignal()

        def __init__(self, home):
            super().__init__(None, Qt.WindowType.Window)
            self.home = home
            self._live = ""
            self.setWindowTitle("ClamAV Suite - Console")
            self.resize(940, 540)
            self.setMinimumSize(420, 220)
            lay = W.QVBoxLayout(self)
            lay.setContentsMargins(8, 8, 8, 8)
            mono = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
            self.view = W.QPlainTextEdit()
            self.view.setReadOnly(True)
            self.view.setMaximumBlockCount(20000)
            self.view.setLineWrapMode(W.QPlainTextEdit.LineWrapMode.NoWrap)
            self.view.setFont(mono)
            self.view.setStyleSheet("QPlainTextEdit { background: #101214; color: #d6dbe0; }")
            self.live_lbl = W.QLabel("")
            self.live_lbl.setFont(mono)
            self.live_lbl.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Fixed)
            self.live_lbl.setMinimumHeight(self.live_lbl.fontMetrics().height() + 10)
            self.live_lbl.setStyleSheet("QLabel { background: #101214; color: #8fd18f; padding: 3px 6px; }")
            lay.addWidget(self.view, 1)
            lay.addWidget(self.live_lbl)
            row = W.QHBoxLayout()
            btn_clear = W.QPushButton("Clear")
            btn_copy = W.QPushButton("Copy all")
            btn_save = W.QPushButton("Save as…")
            self.chk_scroll = W.QCheckBox("Auto-scroll")
            self.chk_scroll.setChecked(True)
            for b in (btn_clear, btn_copy, btn_save, self.chk_scroll):
                row.addWidget(b)
            row.addStretch(1)
            self.btn_full = W.QPushButton("Full screen (F11)")
            self.btn_full.clicked.connect(self.toggle_full)
            QtGui.QShortcut(QtGui.QKeySequence("F11"), self).activated.connect(self.toggle_full)
            QtGui.QShortcut(QtGui.QKeySequence("Esc"), self).activated.connect(
                lambda: self.showNormal() if self.isFullScreen() else None)
            row.addWidget(self.btn_full)
            self.btn_cancel = W.QPushButton("Cancel scan")
            self.btn_cancel.setEnabled(False)
            self.btn_cancel.setStyleSheet("QPushButton:enabled { color: #ff8a80; font-weight: bold; }")
            self.btn_cancel.clicked.connect(self.cancel_requested.emit)
            row.addWidget(self.btn_cancel)
            lay.addLayout(row)
            btn_clear.clicked.connect(self.view.clear)
            btn_copy.clicked.connect(lambda: QtWidgets.QApplication.clipboard().setText(self.view.toPlainText()))
            btn_save.clicked.connect(self.save_as)

        def toggle_full(self):
            self.showNormal() if self.isFullScreen() else self.showFullScreen()

        def set_cancel_enabled(self, on):
            self.btn_cancel.setEnabled(bool(on))

        def line(self, text):
            self.view.appendPlainText(text)
            if self.chk_scroll.isChecked():
                bar = self.view.verticalScrollBar()
                bar.setValue(bar.maximum())

        def live(self, text):
            self._live = text
            self._apply_live()

        def clear_live(self):
            self.live("")

        def _apply_live(self):
            fm = self.live_lbl.fontMetrics()
            self.live_lbl.setText(fm.elidedText(self._live or " ", Qt.TextElideMode.ElideRight,
                                                max(100, self.live_lbl.width() - 16)))

        def resizeEvent(self, event):
            super().resizeEvent(event)
            self._apply_live()

        def save_as(self):
            path, _ = W.QFileDialog.getSaveFileName(self, "Save console output",
                                                    os.path.join(self.home, f"clamsuite_console_{stamp()}.txt"))
            if path:
                try:
                    Path(path).write_text(self.view.toPlainText() + "\n", encoding="utf-8")
                except OSError as exc:
                    W.QMessageBox.warning(self, "Save failed", str(exc))

    class MainWindow(W.QMainWindow):
        console_event = QtCore.pyqtSignal(str, str)

        def __init__(self, cfg_path=None):
            super().__init__()
            self.setWindowTitle("ClamAV Suite")
            self.resize(1020, 780)
            self.setMinimumSize(760, 520)
            self.cfg = Config(cfg_path)
            self.console = ConsoleWindow(self.cfg["user_home"])
            self.console_event.connect(self.on_console_event)
            self.console.cancel_requested.connect(self.cancel_scan)
            self.sleep_guard = SessionSleepGuard()
            self.fallback_lock = SleepInhibitor()
            self.priv = Priv()
            self.daemon = Daemon(self.priv)
            self.quar = Quarantine(self.cfg, self.priv)
            self.engine = None
            self.panes = []
            self.prior_detections = []
            self.last_detections = []
            self._threads = []
            self._q_entries = []
            self.tabs = W.QTabWidget()
            self.setCentralWidget(self.tabs)
            self._build_scan_tab()
            self._build_quarantine_tab()
            self._build_schedule_tab()
            self._build_setup_tab()
            self.timer = QtCore.QTimer(self)
            self.timer.timeout.connect(self.tick)
            self.timer.start(500)
            self.refresh_profile_view()
            self.refresh_setup()
            self.refresh_quarantine()
            self.refresh_schedule()
            make_selectable(self)
            make_selectable(self.console)
            self._boxes_filter = SelectableBoxes(self)
            QtWidgets.QApplication.instance().installEventFilter(self._boxes_filter)
            self.run_task(database_version, lambda res, exc: self.statusBar().showMessage(
                f"Signatures: {res}" if not exc else "ClamAV not found"))

        # ---- helpers ------------------------------------------------------------------------
        def add_pane(self, inner, title, min_h=40):
            pane = Pane(inner, title, min_h)
            self.panes.append(pane)
            return pane

        def shutdown(self):
            """Detach everything that hooks into the whole application, before Qt tears it down."""
            filt, self._boxes_filter = getattr(self, "_boxes_filter", None), None
            app = QtWidgets.QApplication.instance()
            if filt is not None and app is not None:
                app.removeEventFilter(filt)

        def run_task(self, fn, done_cb=None):
            t = FuncThread(fn, self)
            self._threads.append(t)

            def finished(res, exc):
                if done_cb:
                    done_cb(res, exc)
            t.done.connect(finished)
            t.finished.connect(lambda: self._threads.remove(t) if t in self._threads else None)
            t.start()

        def require_priv(self):
            if self.priv.ready:
                return True
            for _ in range(3):
                pw, ok = W.QInputDialog.getText(self, "Administrator password",
                                                "Enter your sudo password (kept in memory only):",
                                                W.QLineEdit.EchoMode.Password)
                if not ok:
                    return False
                if self.priv.verify(pw):
                    return True
                W.QMessageBox.warning(self, "Wrong password", "That password was not accepted.")
            return False

        def log_scan(self, text):
            self.console.line(text)

        def log_setup(self, text):
            self.console.line(text)
            self.statusBar().showMessage(text.splitlines()[0][:150] if text else "", 10000)

        def show_console(self):
            self.console.show()
            self.console.raise_()
            self.console.activateWindow()

        def on_console_event(self, kind, text):
            if kind == "live":
                self.console.live(text)
            elif kind == "clear":
                self.console.clear_live()
            else:
                self.console.line(text)

        # ---- scan tab ---------------------------------------------------------------------------
        def _build_scan_tab(self):
            page = W.QWidget()
            lay = W.QVBoxLayout(page)
            lay.setSpacing(5)
            lay.setContentsMargins(8, 4, 8, 4)

            g1 = W.QGroupBox("What to scan")
            g1l = W.QGridLayout(g1)
            self.profile_combo = W.QComboBox()
            for key in PROFILE_ORDER:
                self.profile_combo.addItem(PROFILE_NAMES[key], key)
            self.profile_combo.setCurrentIndex(max(0, PROFILE_ORDER.index(self.cfg["last_profile"])
                                                   if self.cfg["last_profile"] in PROFILE_ORDER else 0))
            self.profile_desc = W.QLabel()
            self.profile_desc.setWordWrap(True)
            self.targets_list = W.QListWidget()
            self.targets_list.setMinimumHeight(48)
            self.targets_list.setMaximumHeight(64)
            self.excl_label = W.QLabel()
            self.excl_label.setWordWrap(True)
            self.btn_add_files = W.QPushButton("Add files…")
            self.btn_add_folder = W.QPushButton("Add folder…")
            self.btn_clear_sel = W.QPushButton("Clear list")
            self.btn_edit_custom = W.QPushButton("Edit targets / exclusions…")
            g1l.addWidget(self.profile_combo, 0, 0, 1, 2)
            g1l.addWidget(self.profile_desc, 1, 0, 1, 2)
            install_copy(self.targets_list)
            g1l.addWidget(self.add_pane(self.targets_list, "Targets", 40), 2, 0, 1, 2)
            g1l.addWidget(self.excl_label, 3, 0)
            g1l.setColumnStretch(0, 1)
            row = W.QHBoxLayout()
            for b in (self.btn_add_files, self.btn_add_folder, self.btn_clear_sel, self.btn_edit_custom):
                row.addWidget(b)
            g1l.addLayout(row, 3, 1)
            lay.addWidget(g1)

            g2 = W.QGroupBox("How to scan")
            g2l = W.QGridLayout(g2)
            self.engine_combo = W.QComboBox()
            self.engine_combo.addItem("Combined: clamd first, clamscan for files clamd could not read", "combined")
            self.engine_combo.addItem("clamd only (fastest, skips files clamd cannot read)", "clamd")
            self.engine_combo.addItem("clamscan only (standalone, slower start)", "clamscan")
            self.engine_combo.setCurrentIndex(max(0, self.engine_combo.findData(self.cfg["engine"])))
            self.jobs_spin = W.QSpinBox()
            self.jobs_spin.setRange(0, cpu_threads())          # never more workers than CPU threads
            self.jobs_spin.setValue(min(int(self.cfg["jobs"]), cpu_threads()))
            self.jobs_spin.setSpecialValueText(f"Auto ({auto_jobs()} of {cpu_threads()} threads)")
            self.jobs_spin.setSuffix(" threads")
            self.jobs_info = W.QLabel()
            self.jobs_info.setPixmap(self.style().standardIcon(
                W.QStyle.StandardPixmap.SP_MessageBoxInformation).pixmap(16, 16))
            self.jobs_info.setCursor(Qt.CursorShape.WhatsThisCursor)
            self.jobs_info.setToolTip(
                f"Workers = CPU threads used for scanning (this PC has {cpu_threads()}).\n"
                "More threads scan faster but use more CPU and memory and can slow down the PC;\n"
                "fewer threads are gentler.\n"
                f"Auto uses 80% of the threads ({auto_jobs()}). The maximum is {cpu_threads()}.")
            self.chk_update = W.QCheckBox("Update signatures before the scan")
            self.chk_update.setChecked(bool(self.cfg["update_before_scan"]))
            self.chk_quar = W.QCheckBox("Quarantine detections automatically")
            self.chk_quar.setChecked(bool(self.cfg["auto_quarantine"]))
            self.chk_sleep = W.QCheckBox("Prevent sleep while scanning")
            self.chk_sleep.setChecked(bool(self.cfg["prevent_sleep"]))
            self.chk_sleep.setToolTip("Blocks suspend only; the screen can still turn off.")
            self.chk_rescan = W.QCheckBox("Auto-rescan folders of vanished files")
            self.chk_rescan.setChecked(bool(self.cfg["auto_rescan_parents"]))
            self.chk_rescan.setToolTip("Right after the scan, scans the parent folders of files that were "
                                       "deleted or renamed during it. The sleep block stays on in between.")
            self.chk_console = W.QCheckBox("Open the console window when a scan starts")
            self.chk_console.setChecked(bool(self.cfg["show_console"]))
            self.chk_after = W.QCheckBox("When finished:")
            self.chk_after.setToolTip(f"Runs after the scan and any parent-folder rescan. You get "
                                      f"{AFTER_ACTION_DELAY} seconds to cancel. Not remembered between runs.")
            self.after_combo = W.QComboBox()
            for label, key in (("Shut down", "poweroff"), ("Restart", "reboot"), ("Sleep", "suspend")):
                self.after_combo.addItem(label, key)
            self.after_combo.setCurrentIndex(max(0, self.after_combo.findData(self.cfg["after_action"])))
            self.after_combo.setEnabled(False)
            for combo in (self.engine_combo, self.after_combo):
                combo.setSizeAdjustPolicy(W.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                combo.setMinimumContentsLength(10)
            eng_row = W.QHBoxLayout()
            eng_row.addWidget(W.QLabel("Engine:"))
            eng_row.addWidget(self.engine_combo, 1)
            jobs_row = W.QHBoxLayout()
            jobs_row.addWidget(W.QLabel("Workers:"))
            jobs_row.addWidget(self.jobs_info)
            jobs_row.addWidget(self.jobs_spin, 1)
            after_row = W.QHBoxLayout()
            after_row.addWidget(self.chk_after)
            after_row.addWidget(self.after_combo, 1)
            g2l.addLayout(eng_row, 0, 0)
            g2l.addLayout(jobs_row, 0, 1)
            g2l.addWidget(self.chk_update, 1, 0)
            g2l.addWidget(self.chk_quar, 1, 1)
            g2l.addWidget(self.chk_sleep, 2, 0)
            g2l.addWidget(self.chk_rescan, 2, 1)
            g2l.addWidget(self.chk_console, 3, 0)
            g2l.addLayout(after_row, 3, 1)
            g2l.setColumnStretch(0, 1)
            g2l.setColumnStretch(1, 1)
            g2l.setHorizontalSpacing(24)
            lay.addWidget(g2)

            ctl = W.QHBoxLayout()
            self.btn_start = W.QPushButton("Start scan")
            self.btn_start.setDefault(True)
            self.btn_cancel = W.QPushButton("Cancel")
            self.btn_cancel.setEnabled(False)
            ctl.addWidget(self.btn_start)
            ctl.addWidget(self.btn_cancel)
            self.btn_console = W.QPushButton("Console window")
            ctl.addWidget(self.btn_console)
            ctl.addStretch(1)
            lay.addLayout(ctl)
            self.progress = W.QProgressBar()
            self.progress.setRange(0, 1)
            self.progress.setValue(0)
            self.status_lbl = W.QLabel("Ready.")
            self.current_lbl = W.QLabel("")
            self.current_lbl.setStyleSheet("color: gray;")
            lay.addWidget(self.progress)
            lay.addWidget(self.status_lbl)
            lay.addWidget(self.current_lbl)

            det_box = W.QWidget()
            dl = W.QVBoxLayout(det_box)
            dl.setContentsMargins(0, 0, 0, 0)
            drow = W.QHBoxLayout()
            self.btn_det_quar = W.QPushButton("Quarantine selected")
            self.btn_det_ignore = W.QPushButton("Ignore signature (false positive)…")
            drow.addWidget(W.QLabel("Detections"))
            drow.addStretch(1)
            drow.addWidget(self.btn_det_quar)
            drow.addWidget(self.btn_det_ignore)
            dl.addLayout(drow)
            self.det_table = make_table(["File", "Signature", "Status"], 0)
            self.det_table.setColumnWidth(1, 240)
            self.det_table.setColumnWidth(2, 300)
            self.det_table.setMinimumHeight(120)
            dl.addWidget(self.add_pane(self.det_table, "Detections", 80), 1)
            lay.addWidget(det_box, 1)

            self.profile_combo.currentIndexChanged.connect(self.on_profile_changed)
            self.btn_add_files.clicked.connect(self.add_files)
            self.btn_add_folder.clicked.connect(self.add_folder)
            self.btn_clear_sel.clicked.connect(self.clear_selected)
            self.btn_edit_custom.clicked.connect(self.edit_custom)
            self.engine_combo.currentIndexChanged.connect(self.save_scan_options)
            self.jobs_spin.valueChanged.connect(self.save_scan_options)
            self.chk_update.toggled.connect(self.save_scan_options)
            self.chk_quar.toggled.connect(self.save_scan_options)
            self.chk_console.toggled.connect(self.save_scan_options)
            self.chk_sleep.toggled.connect(self.save_scan_options)
            self.chk_rescan.toggled.connect(self.save_scan_options)
            self.after_combo.currentIndexChanged.connect(self.save_scan_options)
            self.chk_after.toggled.connect(self.after_combo.setEnabled)
            self.btn_start.clicked.connect(lambda: self.start_scan())
            self.btn_cancel.clicked.connect(self.cancel_scan)
            self.btn_console.clicked.connect(self.show_console)
            self.btn_det_quar.clicked.connect(self.quarantine_selected_detections)
            self.btn_det_ignore.clicked.connect(self.ignore_selected_detection)
            self.tabs.addTab(scrollable(page), "Scan")

        def save_scan_options(self):
            self.cfg["engine"] = self.engine_combo.currentData()
            self.cfg["jobs"] = self.jobs_spin.value()
            self.cfg["update_before_scan"] = self.chk_update.isChecked()
            self.cfg["auto_quarantine"] = self.chk_quar.isChecked()
            self.cfg["show_console"] = self.chk_console.isChecked()
            self.cfg["prevent_sleep"] = self.chk_sleep.isChecked()
            self.cfg["auto_rescan_parents"] = self.chk_rescan.isChecked()
            self.cfg["after_action"] = self.after_combo.currentData()
            self.cfg.save()

        def on_profile_changed(self):
            self.cfg["last_profile"] = self.profile_combo.currentData()
            self.cfg.save()
            self.refresh_profile_view()

        def refresh_profile_view(self):
            key = self.profile_combo.currentData()
            prof = resolve_profile(key, self.cfg)
            self.profile_desc.setText(prof["desc"])
            self.targets_list.clear()
            self.targets_list.addItems(prof["targets"] or ["(nothing selected yet)"])
            ex = all_exclusions(prof, self.cfg)
            self.excl_label.setText("Excluded: " + (", ".join(ex) if ex else "nothing"))
            for b in (self.btn_add_files, self.btn_add_folder, self.btn_clear_sel):
                b.setVisible(key == "selected")
            self.btn_edit_custom.setVisible(key == "custom")

        def add_files(self):
            files, _ = W.QFileDialog.getOpenFileNames(self, "Select files to scan", self.cfg["user_home"])
            self._add_selected(files)

        def add_folder(self):
            folder = W.QFileDialog.getExistingDirectory(self, "Select a folder to scan", self.cfg["user_home"])
            self._add_selected([folder] if folder else [])

        def _add_selected(self, paths):
            cur = self.cfg["selected_targets"]
            for p in paths:
                if p and p not in cur:
                    cur.append(p)
            self.cfg.save()
            self.refresh_profile_view()

        def clear_selected(self):
            self.cfg["selected_targets"] = []
            self.cfg.save()
            self.refresh_profile_view()

        def edit_custom(self):
            cp = self.cfg["custom_profile"]
            dlg = ListEditDialog(cp["targets"], cp["exclusions"], self)
            if dlg.exec():
                cp["targets"], cp["exclusions"] = dlg.values()
                self.cfg.save()
                self.refresh_profile_view()

        # ---- running a scan ---------------------------------------------------------------------
        def start_scan(self, override_targets=None, name=None, is_rescan=False):
            if self.engine and not self.engine.finished:
                return
            key = "selected" if override_targets is not None else self.profile_combo.currentData()
            prof = resolve_profile(key, self.cfg, override_targets)
            if name:
                prof["name"] = name
            if not prof["targets"]:
                W.QMessageBox.information(self, "Nothing to scan", "Add at least one file or folder first.")
                return
            missing = [d["name"] for d in check_dependencies() if d["required"] and not d["ok"]]
            if missing:
                W.QMessageBox.warning(self, "Missing dependencies",
                                      "Missing: " + ", ".join(missing) + "\n\nOpen the Setup tab to install them.")
                self.tabs.setCurrentIndex(3)
                return
            mode = self.engine_combo.currentData()
            if mode == "clamd" and not self.daemon.service:
                W.QMessageBox.warning(self, "clamd missing", "The clamd service is not installed (Setup tab).")
                return
            if not self.require_priv():
                return
            if self.chk_quar.isChecked() and not self.quar.ready:
                ans = W.QMessageBox.question(self, "Quarantine folder",
                                             "No quarantine folder is set up yet. Set it up now?\n\n"
                                             "(No = scan without quarantining)")
                if ans == SB.Yes:
                    self.choose_quarantine_dir()
            self.engine = ScanEngine(self.cfg, self.priv, prof, mode, jobs=self.jobs_spin.value(),
                                     update_first=self.chk_update.isChecked() and not is_rescan,
                                     auto_quarantine=self.chk_quar.isChecked() and self.quar.ready,
                                     is_rescan=is_rescan)
            self.prior_detections = list(self.last_detections) if is_rescan else []
            self.det_table.setRowCount(len(self.prior_detections))
            self.fill_detections([])
            self.console.live("")
            self.console.line("")
            self.console.line("=" * 72)
            if self.chk_console.isChecked():
                self.show_console()
            self.btn_start.setEnabled(False)
            self.btn_cancel.setEnabled(True)
            self.progress.setRange(0, 0)
            self.log_scan(f"Profile: {prof['name']} | engine: {mode} | workers: {self.engine.jobs}")
            self.engine.hold_sleep_lock = False          # the window holds the block for the whole chain
            self.engine.start()
            if self.chk_sleep.isChecked():
                self.hold_sleep_blocks()
            else:
                self.release_sleep_blocks()
            self.console.set_cancel_enabled(True)

        def hold_sleep_blocks(self):
            """One block is enough: the systemd one is only the fallback when KDE's call fails."""
            if not self.sleep_guard.start("Antivirus scan in progress"):
                self.fallback_lock.start("Antivirus scan in progress")

        def release_sleep_blocks(self):
            self.sleep_guard.stop()
            self.fallback_lock.stop()

        def cancel_scan(self):
            if self.engine and not self.engine.finished:
                self.btn_cancel.setEnabled(False)
                self.console.set_cancel_enabled(False)
                self.status_lbl.setText("Cancelling…")
                self.run_task(self.engine.cancel)

        def tick(self):
            eng = self.engine
            if not eng:
                return
            try:
                while True:
                    self.log_scan(eng.logq.get_nowait())
            except queue.Empty:
                pass
            snap = eng.snapshot()
            scanning = snap["phase"].startswith(("Scanning", "Retrying"))
            if scanning and snap["total"] > 0:
                self.progress.setRange(0, snap["total"])
                self.progress.setValue(min(snap["scanned"], snap["total"]))
            elif not snap["finished"]:
                self.progress.setRange(0, 0)
            now = time.time()
            hist = getattr(self, "_rate_hist", None)
            if hist is None or snap["scanned"] < (hist[-1][1] if hist else 0) or not scanning:
                hist = self._rate_hist = []
            if scanning:
                hist.append((now, snap["scanned"]))
                while len(hist) > 2 and now - hist[0][0] > 10:
                    hist.pop(0)
            if len(hist) >= 2 and hist[-1][0] - hist[0][0] >= 2:
                rate = (hist[-1][1] - hist[0][1]) / (hist[-1][0] - hist[0][0])   # last ~10 s
            else:
                rate = snap["scanned"] / snap["elapsed"] if snap["elapsed"] > 1 else 0
            text = snap["phase"]
            if snap["total"]:
                text += f"  |  {snap['scanned']:,} / {snap['total']:,} files ({snap['scanned'] * 100 // snap['total']}%)"
            if rate:
                remain = (snap["total"] - snap["scanned"]) / rate if scanning and rate >= 0.5 else 0
                text += f"  |  {rate:,.0f} files/s" + (f"  |  ETA {hms(remain)}" if remain else "")
            text += f"  |  {len(snap['detections'])} detection(s)  |  {hms(snap['elapsed'])}"
            if snap["live"] and snap["phase"].startswith("Updating"):
                text = f"{snap['phase']}  |  {snap['live']}"
            self.status_lbl.setText(text)
            self.console.live(text)
            fm = self.current_lbl.fontMetrics()
            self.current_lbl.setText(fm.elidedText(snap["recent"], Qt.TextElideMode.ElideMiddle,
                                                   max(200, self.current_lbl.width())))
            if len(self.prior_detections) + len(snap["detections"]) != self.det_table.rowCount():
                self.fill_detections(snap["detections"])
            if snap["finished"]:
                self.on_scan_finished()

        def fill_detections(self, dets):
            dets = list(getattr(self, "prior_detections", [])) + list(dets)
            self.last_detections = dets
            self.det_table.setRowCount(len(dets))
            labels = {"detected": "Detected", "quarantined": "Quarantined", "review": "Needs review",
                      "failed": "Not quarantined"}
            for i, d in enumerate(dets):
                status = labels.get(d.status, d.status) + (f" - {d.note}" if d.note else "")
                set_row(self.det_table, i, [d.path, d.signature, status])

        def on_scan_finished(self):
            eng, self.engine = self.engine, None
            while not eng.logq.empty():
                self.log_scan(eng.logq.get_nowait())
            self.btn_start.setEnabled(True)
            self.btn_cancel.setEnabled(False)
            self.console.set_cancel_enabled(False)
            self.progress.setRange(0, 1)
            res = eng.result
            self.progress.setValue(1 if res and not res["cancelled"] else 0)
            self.fill_detections(eng.detections)
            self.refresh_quarantine()
            self.console.clear_live()
            self.console.line("")
            if res:
                for ln in summarize(res).splitlines():
                    self.console.line(ln)
                for d in eng.detections:
                    self.console.line(f"  DETECTED {d.path}: {d.signature} [{d.status}]")
                if res["gone"]:
                    self.console.line("Vanished during the scan:")
                    for p in sorted(res["gone"])[:100]:
                        self.console.line("  " + p)
                if res["unreadable"]:
                    self.console.line("Exist but could not be scanned:")
                    for p in res["unreadable"][:100]:
                        self.console.line("  " + p)
            else:
                self.console.line("Scan failed: " + ((eng.error or "unknown error").strip().splitlines() or ["?"])[-1])
            if not res:
                self.release_sleep_blocks()
                W.QMessageBox.critical(self, "Scan failed", eng.error or "Unknown error")
                self.status_lbl.setText("Scan failed.")
                return
            self.status_lbl.setText(summarize(res).splitlines()[0])
            parents = res["rescan_parents"] if (res["gone"] and not eng.is_rescan and not res["cancelled"]) else []
            if parents and self.chk_rescan.isChecked():
                self.console.line("")
                self.console.line(f"Auto-rescan: scanning the parent folder(s) of {len(res['gone'])} vanished "
                                  f"file(s) now ({len(parents)} folder(s)).")
                self.start_scan(override_targets=parents, name="Rescan of parent folders", is_rescan=True)
                if self.engine is not None:
                    return                    # sleep blocks stay held; the action waits for the rescan
            self.release_sleep_blocks()
            action = None
            if self.chk_after.isChecked() and not res["cancelled"] and not res["error"]:
                action = self.after_combo.currentData()
            if action:                        # unattended: no modal dialogs that would block the action
                if parents and not self.chk_rescan.isChecked():
                    self.console.line(f"{len(res['gone'])} file(s) vanished; their parent folders were not "
                                      f"rescanned (auto-rescan is off).")
                self.start_countdown(action, summarize(res).splitlines()[0])
                return
            icon = (W.QMessageBox.Icon.Critical if res["detections"] or res["error"] else
                    W.QMessageBox.Icon.Warning if (res["cancelled"] or res["gone"] or res["unreadable"]
                                                   or res["unaccounted"]) else W.QMessageBox.Icon.Information)
            box = W.QMessageBox(icon, "Scan finished", summarize(res), SB.Ok, self)
            details = []
            for d in eng.detections:
                details.append(f"{d.path}: {d.signature} [{d.status}{': ' + d.note if d.note else ''}]")
            if res["gone"]:
                details += ["", "Vanished during the scan:"] + sorted(res["gone"])[:200]
            if res["unreadable"]:
                details += ["", "Exist but could not be scanned:"] + res["unreadable"][:200]
            if res["error"]:
                details += ["", res["error"]]
            if details:
                box.setDetailedText("\n".join(details))
            box.exec()
            if parents:
                sample = "\n".join(sorted(res["gone"])[:8])
                more = f"\n… and {len(res['gone']) - 8} more" if len(res["gone"]) > 8 else ""
                ans = W.QMessageBox.question(
                    self, "Files vanished during the scan",
                    f"{len(res['gone'])} file(s) were deleted or renamed while the scan ran:\n\n{sample}{more}\n\n"
                    f"Scan their parent folder(s) again ({len(parents)} folder(s))?")
                if ans == SB.Yes:
                    self.start_scan(override_targets=parents, name="Rescan of parent folders", is_rescan=True)

        def start_countdown(self, key, headline):
            verb, title = {"poweroff": ("shut down", "Shut down"), "reboot": ("restart", "Restart"),
                           "suspend": ("go to sleep", "Sleep")}[key]
            dlg = W.QMessageBox(W.QMessageBox.Icon.Warning, f"{title} after the scan", "", parent=self)
            dlg.addButton(f"{title} now", W.QMessageBox.ButtonRole.AcceptRole)
            cancel_btn = dlg.addButton("Cancel", W.QMessageBox.ButtonRole.RejectRole)
            dlg.setDefaultButton(cancel_btn)
            dlg.setEscapeButton(cancel_btn)
            state = {"left": AFTER_ACTION_DELAY}

            def render():
                dlg.setText(f"{headline}\n\nThe computer will {verb} in {state['left']} s.")

            timer = QtCore.QTimer(dlg)
            timer.setInterval(1000)

            def on_tick():
                state["left"] -= 1
                if state["left"] <= 0:
                    dlg.done(1)
                else:
                    render()

            def on_done(_code):
                timer.stop()
                if dlg.clickedButton() is cancel_btn:
                    self.console.line(f"Cancelled: the computer will not {verb}.")
                    return
                self.console.line(f"Running: systemctl {key}")
                if not self.require_priv():
                    return
                self.run_task(lambda: self.priv.run(["systemctl", key], timeout=60),
                              lambda r, e: r and r[0] != 0 and W.QMessageBox.warning(
                                  self, title, f"systemctl {key} failed: {r[2].strip()}"))

            timer.timeout.connect(on_tick)
            dlg.finished.connect(on_done)
            render()
            self.console.line("")
            self.console.line(f"After the scan: the computer will {verb} in {AFTER_ACTION_DELAY} s unless you cancel.")
            self._after_dlg = dlg
            timer.start()
            dlg.open()

        def quarantine_selected_detections(self):
            rows = selected_rows(self.det_table)
            todo = [self.last_detections[r] for r in rows
                    if r < len(self.last_detections) and self.last_detections[r].status != "quarantined"]
            if not todo:
                return
            if not self.quar.ready and not self.choose_quarantine_dir():
                return
            if not self.require_priv():
                return
            if any(is_system_path(d.path) for d in todo):
                if W.QMessageBox.question(self, "System files",
                                          "Some selected files are system files. Quarantining a real system "
                                          "file can break the OS (these are often false positives).\n\nContinue?"
                                          ) != SB.Yes:
                    return

            def job():
                for d in todo:
                    try:
                        entry = self.quar.quarantine(d.path, d.signature)
                        d.status, d.note, d.qid = "quarantined", "", entry["id"]
                    except Exception as exc:               # noqa: BLE001
                        d.status, d.note = "failed", str(exc)
            self.run_task(job, lambda r, e: (self.fill_detections(self.last_detections), self.refresh_quarantine()))

        def ignore_selected_detection(self):
            rows = selected_rows(self.det_table)
            if not rows or rows[0] >= len(self.last_detections):
                return
            self._ignore_signature(self.last_detections[rows[0]].signature)

        def _ignore_signature(self, sig):
            ans = W.QMessageBox.warning(
                self, "Ignore signature",
                f"Tell ClamAV to stop reporting '{sig}' for ALL files, not just this one?\n\n"
                "Only do this for a confirmed false positive (for example after checking the file's hash on "
                "VirusTotal against the vendor's release).", SB.Yes | SB.No, SB.No)
            if ans != SB.Yes or not self.require_priv():
                return
            self.run_task(lambda: ignore_signature(self.priv, sig, self.daemon),
                          lambda res, exc: W.QMessageBox.information(self, "Ignore signature",
                                                                    res[1] if res else str(exc)))

        # ---- quarantine tab ---------------------------------------------------------------------
        def _build_quarantine_tab(self):
            page = W.QWidget()
            lay = W.QVBoxLayout(page)
            self.q_folder_lbl = W.QLabel()
            self.q_folder_lbl.setWordWrap(True)
            lay.addWidget(self.q_folder_lbl)
            self.q_table = make_table(["Original location", "Signature", "Quarantined", "Size"], 0)
            self.q_table.setColumnWidth(1, 230)
            self.q_table.setColumnWidth(2, 150)
            self.q_table.setColumnWidth(3, 80)
            lay.addWidget(self.add_pane(self.q_table, "Quarantine", 80), 1)
            row = W.QHBoxLayout()
            self.btn_q_restore = W.QPushButton("Restore")
            self.btn_q_delete = W.QPushButton("Delete permanently")
            self.btn_q_ignore = W.QPushButton("Ignore signature…")
            self.btn_q_refresh = W.QPushButton("Refresh")
            self.btn_q_setup = W.QPushButton("Set up quarantine folder…")
            for b in (self.btn_q_restore, self.btn_q_delete, self.btn_q_ignore, self.btn_q_refresh, self.btn_q_setup):
                row.addWidget(b)
            row.addStretch(1)
            lay.addLayout(row)
            note = W.QLabel("Quarantined files are moved into a root-only folder (mode 700), renamed and set to "
                            "mode 000, so nothing can open or run them. Restore puts a file back with its "
                            "original owner and permissions (never overwriting an existing file).")
            note.setWordWrap(True)
            note.setStyleSheet("color: gray;")
            lay.addWidget(note)
            self.btn_q_restore.clicked.connect(self.q_restore)
            self.btn_q_delete.clicked.connect(self.q_delete)
            self.btn_q_ignore.clicked.connect(self.q_ignore)
            self.btn_q_refresh.clicked.connect(self.refresh_quarantine)
            self.btn_q_setup.clicked.connect(self.choose_quarantine_dir)
            self.tabs.addTab(scrollable(page), "Quarantine")

        def choose_quarantine_dir(self):
            box = W.QMessageBox(W.QMessageBox.Icon.Question, "Quarantine folder",
                                "Where should detected files be quarantined?\n\nThe folder is created as root "
                                "with mode 700.", parent=self)
            default_dir = default_quarantine_dir(self.cfg["user_home"])
            default_btn = box.addButton(f"Use default ({default_dir})", W.QMessageBox.ButtonRole.AcceptRole)
            choose_btn = box.addButton("Choose folder…", W.QMessageBox.ButtonRole.ActionRole)
            box.addButton(SB.Cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is default_btn:
                directory = self.cfg["quarantine_dir"] or default_dir
            elif clicked is choose_btn:
                directory = W.QFileDialog.getExistingDirectory(self, "Choose the quarantine folder",
                                                               self.cfg["user_home"])
                if not directory:
                    return False
            else:
                return False
            if not self.require_priv():
                return False
            ok, msg = self.quar.setup(directory)
            (W.QMessageBox.information if ok else W.QMessageBox.warning)(self, "Quarantine folder", msg)
            self.refresh_quarantine()
            self.refresh_profile_view()
            return ok

        def refresh_quarantine(self):
            if self.quar.ready:
                self.q_folder_lbl.setText(f"Quarantine folder: {self.cfg['quarantine_dir']}")
            else:
                self.q_folder_lbl.setText("Quarantine folder: not set up yet. Use the button below.")
            self._q_entries = self.quar.load()
            self.q_table.setRowCount(len(self._q_entries))
            for i, e in enumerate(self._q_entries):
                set_row(self.q_table, i, [e["original_path"], e["signature"],
                                          e["detected_at"].replace("T", " "), human_bytes(e["size"])])

        def _q_selected(self):
            return [self._q_entries[r] for r in selected_rows(self.q_table) if r < len(self._q_entries)]

        def q_restore(self):
            sel = self._q_selected()
            if not sel or not self.require_priv():
                return
            if W.QMessageBox.question(self, "Restore", f"Restore {len(sel)} file(s) to their original location?\n\n"
                                                      "They were flagged as infected.") != SB.Yes:
                return

            def job():
                return [self.quar.restore(e["id"]) for e in sel]
            self.run_task(job, lambda res, exc: (
                self.refresh_quarantine(),
                W.QMessageBox.information(self, "Restored", "\n".join(res)) if res
                else W.QMessageBox.warning(self, "Restore failed", str(exc))))

        def q_delete(self):
            sel = self._q_selected()
            if not sel or not self.require_priv():
                return
            if W.QMessageBox.question(self, "Delete permanently",
                                      f"Permanently delete {len(sel)} quarantined file(s)?") != SB.Yes:
                return

            def job():
                for e in sel:
                    self.quar.delete(e["id"])
            self.run_task(job, lambda res, exc: (
                self.refresh_quarantine(),
                W.QMessageBox.warning(self, "Delete failed", str(exc)) if exc else None))

        def q_ignore(self):
            sel = self._q_selected()
            if sel:
                self._ignore_signature(sel[0]["signature"])

        # ---- schedule tab -------------------------------------------------------------------------
        def _build_schedule_tab(self):
            page = W.QWidget()
            lay = W.QVBoxLayout(page)
            self.sch_status = W.QLabel()
            self.sch_status.setWordWrap(True)
            lay.addWidget(self.sch_status)
            g = W.QGroupBox("Scheduled scan (systemd timer, runs as root while you are away)")
            gl = W.QFormLayout(g)
            sch = self.cfg["schedule"]
            self.sch_freq = W.QComboBox()
            self.sch_freq.addItem("Every day", "daily")
            self.sch_freq.addItem("Every week", "weekly")
            self.sch_freq.setCurrentIndex(max(0, self.sch_freq.findData(sch["freq"])))
            self.sch_day = W.QComboBox()
            for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
                self.sch_day.addItem(d)
            self.sch_day.setCurrentText(sch["weekday"])
            self.sch_time = W.QTimeEdit(QtCore.QTime.fromString(sch["time"], "HH:mm"))
            self.sch_time.setDisplayFormat("HH:mm")
            self.sch_profile = W.QComboBox()
            for key in PROFILE_ORDER:
                if key != "selected":
                    self.sch_profile.addItem(PROFILE_NAMES[key], key)
            self.sch_profile.setCurrentIndex(max(0, self.sch_profile.findData(sch["profile"])))
            self.sch_engine = W.QComboBox()
            self.sch_engine.addItem("Combined (clamd, then clamscan)", "combined")
            self.sch_engine.addItem("clamd only", "clamd")
            self.sch_engine.addItem("clamscan only", "clamscan")
            self.sch_engine.setCurrentIndex(max(0, self.sch_engine.findData(sch["engine"])))
            gl.addRow("Frequency:", self.sch_freq)
            gl.addRow("Day (weekly):", self.sch_day)
            gl.addRow("Time:", self.sch_time)
            gl.addRow("What to scan:", self.sch_profile)
            gl.addRow("Engine:", self.sch_engine)
            lay.addWidget(g)
            gx = W.QGroupBox("Exclusions for scheduled scans")
            gxl = W.QVBoxLayout(gx)
            self.sch_excl = W.QListWidget()
            self.sch_excl.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
            self.sch_excl.setMinimumHeight(60)
            self.sch_excl.setMaximumHeight(120)
            for e in sch.get("exclusions", []):
                self.sch_excl.addItem(e)
            install_copy(self.sch_excl)
            gxl.addWidget(self.add_pane(self.sch_excl, "Scheduled-scan exclusions", 40))
            xrow = W.QHBoxLayout()
            for text, slot in (("Add folder…", self.sch_excl_folder), ("Add files…", self.sch_excl_files),
                               ("Add drive…", self.sch_excl_drive), ("Remove selected", self.sch_excl_remove)):
                b = W.QPushButton(text)
                b.clicked.connect(slot)
                xrow.addWidget(b)
            xrow.addStretch(1)
            gxl.addLayout(xrow)
            xnote = W.QLabel("Skipped by the scheduled scan in addition to the exclusions of the chosen profile "
                             "and the quarantine folder. Changes apply from the next scheduled run.")
            xnote.setWordWrap(True)
            xnote.setStyleSheet("color: gray;")
            gxl.addWidget(xnote)
            lay.addWidget(gx)
            row = W.QHBoxLayout()
            self.btn_sch_apply = W.QPushButton("Enable / update schedule")
            self.btn_sch_off = W.QPushButton("Disable schedule")
            self.btn_sch_now = W.QPushButton("Run it now")
            for b in (self.btn_sch_apply, self.btn_sch_off, self.btn_sch_now):
                row.addWidget(b)
            row.addStretch(1)
            lay.addLayout(row)
            note = W.QLabel("The timer runs this script with --headless as root. When you enable the schedule you "
                            "choose where it runs from (a root-owned copy is recommended); keep the script "
                            "there afterwards. Scheduled scans update signatures, quarantine detections the "
                            "same way, write a log to your home folder and send a desktop notification when "
                            "something is found. They use the quarantine folder from the Quarantine tab.")
            note.setWordWrap(True)
            note.setStyleSheet("color: gray;")
            lay.addWidget(note)
            lay.addStretch(1)
            self.btn_sch_apply.clicked.connect(self.sch_apply)
            self.btn_sch_off.clicked.connect(self.sch_off)
            self.btn_sch_now.clicked.connect(self.sch_now)
            self.tabs.addTab(scrollable(page), "Schedule")

        def sch_excl_save(self):
            items = []
            for i in range(self.sch_excl.count()):
                t = self.sch_excl.item(i).text()
                if t not in items:
                    items.append(t)
            self.cfg["schedule"]["exclusions"] = items
            self.cfg.save()

        def _sch_excl_add(self, paths):
            have = {self.sch_excl.item(i).text() for i in range(self.sch_excl.count())}
            for p in paths:
                p = p.rstrip("/") or "/"
                if p and p not in have:
                    self.sch_excl.addItem(p)
                    have.add(p)
            self.sch_excl_save()

        def sch_excl_folder(self):
            d = W.QFileDialog.getExistingDirectory(self, "Exclude a folder", self.cfg["user_home"])
            if d:
                self._sch_excl_add([d])

        def sch_excl_files(self):
            files, _ = W.QFileDialog.getOpenFileNames(self, "Exclude files", self.cfg["user_home"])
            self._sch_excl_add(files)

        def sch_excl_drive(self):
            drives = mounted_drives()
            if not drives:
                W.QMessageBox.information(self, "Drives", "No mounted drives found (besides / and /boot).")
                return
            labels = [f"{mp}   ({fs}, {dev})" for mp, fs, dev in drives]
            choice, ok = W.QInputDialog.getItem(self, "Exclude a drive", "Mounted drive:", labels, 0, False)
            if ok:
                self._sch_excl_add([drives[labels.index(choice)][0]])

        def sch_excl_remove(self):
            for item in self.sch_excl.selectedItems():
                self.sch_excl.takeItem(self.sch_excl.row(item))
            self.sch_excl_save()

        def refresh_schedule(self):
            self.sch_status.setText("Status: " + schedule_status())

        def ask_script_location(self):
            """Returns (script_path, install_copy) or None."""
            box = W.QMessageBox(
                W.QMessageBox.Icon.Question, "Script location",
                f"Scheduled scans run this script as root:\n\n{SCRIPT_PATH}\n\n"
                "It has to stay there, or the schedule stops working. A root-owned copy is safer: a root "
                "service should not run a file that your own account (or anything running as you) can edit. "
                "After updating the script, press 'Enable / update schedule' again to refresh the copy.",
                parent=self)
            copy_btn = box.addButton(f"Install a root-owned copy ({ROOT_COPY})", W.QMessageBox.ButtonRole.AcceptRole)
            here_btn = box.addButton("Use the current location", W.QMessageBox.ButtonRole.ActionRole)
            pick_btn = box.addButton("Choose another file…", W.QMessageBox.ButtonRole.ActionRole)
            box.addButton(SB.Cancel)
            box.setDefaultButton(copy_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked is copy_btn:
                return SCRIPT_PATH, True
            if clicked is here_btn:
                return SCRIPT_PATH, False
            if clicked is pick_btn:
                path, _ = W.QFileDialog.getOpenFileName(self, "Select clamav-suite.py",
                                                        os.path.dirname(SCRIPT_PATH), "Python files (*.py);;All files (*)")
                return (path, False) if path else None
            return None

        def sch_apply(self):
            sch = self.cfg["schedule"]
            sch.update({"freq": self.sch_freq.currentData(), "weekday": self.sch_day.currentText(),
                        "time": self.sch_time.time().toString("HH:mm"), "profile": self.sch_profile.currentData(),
                        "engine": self.sch_engine.currentData()})
            self.cfg.save()
            if not self.require_priv():
                return
            where = self.ask_script_location()
            if where is None:
                return
            sch["script"], sch["install_copy"] = where
            self.cfg.save()
            if not self.quar.ready and self.cfg["auto_quarantine"]:
                if not self.choose_quarantine_dir():
                    return
            self.run_task(lambda: apply_schedule(self.priv, self.cfg), self._sch_done)

        def sch_off(self):
            if self.require_priv():
                self.run_task(lambda: remove_schedule(self.priv, self.cfg), self._sch_done)

        def _sch_done(self, res, exc):
            msg = res[1] if res else str(exc)
            (W.QMessageBox.information if res and res[0] else W.QMessageBox.warning)(self, "Schedule", msg)
            self.refresh_schedule()

        def sch_now(self):
            if not self.require_priv():
                return
            self.run_task(lambda: self.priv.run(["systemctl", "start", "--no-block", f"{UNIT}.service"]),
                          lambda res, exc: W.QMessageBox.information(
                              self, "Schedule", "Started. Follow it with: journalctl -fu " + UNIT
                              if res and res[0] == 0 else (res[2] if res else str(exc))))

        # ---- setup tab ----------------------------------------------------------------------------
        def _build_setup_tab(self):
            page = W.QWidget()
            lay = W.QVBoxLayout(page)
            g1 = W.QGroupBox("Dependencies")
            g1l = W.QVBoxLayout(g1)
            self.dep_table = make_table(["Component", "What it is for", "Status", "Path"], 1)
            self.dep_table.setColumnWidth(0, 120)
            self.dep_table.setColumnWidth(2, 90)
            self.dep_table.setColumnWidth(3, 200)
            self.dep_table.setMaximumHeight(300)
            g1l.addWidget(self.add_pane(self.dep_table, "Components", 80))
            row = W.QHBoxLayout()
            self.btn_recheck = W.QPushButton("Re-check")
            self.btn_install = W.QPushButton("Install missing ClamAV packages")
            row.addWidget(self.btn_recheck)
            row.addWidget(self.btn_install)
            row.addStretch(1)
            g1l.addLayout(row)
            lay.addWidget(g1)

            g2 = W.QGroupBox("clamd (the daemon)")
            g2l = W.QGridLayout(g2)
            self.daemon_lbl = W.QLabel()
            self.btn_d_start = W.QPushButton("Start now")
            self.btn_d_stop = W.QPushButton("Stop now")
            self.chk_boot = W.QCheckBox("Start clamd at boot")
            self.chk_keep = W.QCheckBox("Keep clamd running after scans (otherwise a scan stops a clamd it started)")
            self.chk_keep.setChecked(bool(self.cfg["keep_clamd_running"]))
            self.conf_lbl = W.QLabel()
            self.conf_lbl.setWordWrap(True)
            self.btn_fixconf = W.QPushButton("Fix clamd / freshclam config")
            self.selinux_lbl = W.QLabel()
            self.selinux_lbl.setWordWrap(True)
            self.btn_selinux = W.QPushButton("Allow clamd to scan system files")
            g2l.addWidget(self.daemon_lbl, 0, 0, 1, 3)
            btn_row = W.QHBoxLayout()
            btn_row.addWidget(self.btn_d_start)
            btn_row.addWidget(self.btn_d_stop)
            btn_row.addStretch(1)
            g2l.addLayout(btn_row, 1, 0, 1, 3)
            g2l.addWidget(self.chk_boot, 2, 0, 1, 3)
            g2l.addWidget(self.chk_keep, 3, 0, 1, 3)
            g2l.addWidget(self.conf_lbl, 4, 0, 1, 2)
            g2l.addWidget(self.btn_fixconf, 4, 2)
            g2l.addWidget(self.selinux_lbl, 5, 0, 1, 2)
            g2l.addWidget(self.btn_selinux, 5, 2)
            g2l.setColumnStretch(0, 1)
            lay.addWidget(g2)

            g3 = W.QGroupBox("Signatures")
            g3l = W.QHBoxLayout(g3)
            self.db_lbl = W.QLabel("")
            self.btn_update = W.QPushButton("Update signatures now")
            g3l.addWidget(self.db_lbl, 1)
            g3l.addWidget(self.btn_update)
            lay.addWidget(g3)
            hint_row = W.QHBoxLayout()
            hint = W.QLabel("Output of updates and installs appears in the console window.")
            hint.setStyleSheet("color: gray;")
            self.btn_console2 = W.QPushButton("Open console window")
            hint_row.addWidget(hint)
            hint_row.addWidget(self.btn_console2)
            hint_row.addStretch(1)
            lay.addLayout(hint_row)
            lay.addStretch(1)

            self.btn_recheck.clicked.connect(self.refresh_setup)
            self.btn_install.clicked.connect(self.install_missing)
            self.btn_d_start.clicked.connect(lambda: self.daemon_action("start"))
            self.btn_d_stop.clicked.connect(lambda: self.daemon_action("stop"))
            self.chk_boot.clicked.connect(self.toggle_boot)
            self.chk_keep.toggled.connect(self.toggle_keep)
            self.btn_fixconf.clicked.connect(self.fix_configs)
            self.btn_selinux.clicked.connect(self.fix_selinux)
            self.btn_update.clicked.connect(self.update_now)
            self.btn_console2.clicked.connect(self.show_console)
            self.tabs.addTab(scrollable(page), "Setup")

        def refresh_setup(self):
            deps = check_dependencies()
            self.dep_table.setRowCount(len(deps))
            for i, d in enumerate(deps):
                status = "OK" if d["ok"] else ("MISSING" if d["required"] else "optional")
                set_row(self.dep_table, i, [d["name"], d["desc"], status, d["path"] or ""])
            self.daemon.refresh()
            d = self.daemon
            if d.service:
                self.daemon_lbl.setText(f"Service: {d.service}  |  running: {'yes' if d.is_active() else 'no'}  |  "
                                        f"starts at boot: {'yes' if d.is_enabled() else 'no'}")
            else:
                self.daemon_lbl.setText("The clamd service is not installed.")
            self.chk_boot.setEnabled(bool(d.service))
            self.chk_boot.setChecked(d.is_enabled())
            for b in (self.btn_d_start, self.btn_d_stop):
                b.setEnabled(bool(d.service))
            problems = []
            for path, kind in ((d.conf, "clamd"), (freshclam_conf_path(), "freshclam")):
                if os.path.exists(path):
                    try:
                        text = Path(path).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    problems += [f"{path}: {m}" for m in conf_issues(text, kind)]
            self.conf_lbl.setText("Config: " + ("OK" if not problems else "\n".join(problems)))
            self.btn_fixconf.setEnabled(bool(problems))
            enforcing, boolean = selinux_state(self.priv)
            if boolean is None:
                self.selinux_lbl.setText("SELinux: not enforcing or not available - nothing to do.")
                self.btn_selinux.setEnabled(False)
            else:
                self.selinux_lbl.setText(f"SELinux: enforcing, antivirus_can_scan_system is "
                                         f"{'ON' if boolean else 'OFF (clamd cannot read many system files)'}")
                self.btn_selinux.setEnabled(not boolean)
            self.db_lbl.setText("Installed: " + database_version())

        def install_missing(self):
            pm = package_manager()
            cmd = install_command(pm) if pm else None
            if not cmd:
                W.QMessageBox.warning(self, "Install", "No supported package manager found (dnf, apt, pacman, zypper).")
                return
            if W.QMessageBox.question(self, "Install", "Run:\n\nsudo " + " ".join(cmd)) != SB.Yes or not self.require_priv():
                return
            self.show_console()
            self.console.line("$ sudo " + " ".join(cmd))
            self.btn_install.setEnabled(False)

            def done(rc, exc):
                self.btn_install.setEnabled(True)
                self.console.clear_live()
                self.log_setup(f"Install finished (exit code {rc})" if exc is None else f"Install failed: {exc}")
                self.refresh_setup()
            self.run_task(lambda: stream_command(self.priv, cmd, self.console_event.emit), done)

        def daemon_action(self, action):
            if not self.require_priv():
                return
            fn = self.daemon.start if action == "start" else self.daemon.stop
            self.run_task(fn, lambda res, exc: (
                self.log_setup(f"clamd {action}: " + ("ok" if res and res[0] == 0 else (res[2] if res else str(exc)))),
                self.refresh_setup()))

        def toggle_boot(self):
            want = self.chk_boot.isChecked()
            if not self.require_priv():
                self.chk_boot.setChecked(not want)
                return
            self.run_task(lambda: self.daemon.set_enabled(want), lambda res, exc: (
                self.log_setup(f"clamd start at boot: {'enabled' if want else 'disabled'}"
                               if res and res[0] == 0 else (res[2] if res else str(exc))),
                self.refresh_setup()))

        def toggle_keep(self, on):
            self.cfg["keep_clamd_running"] = bool(on)
            self.cfg.save()

        def fix_configs(self):
            if not self.require_priv():
                return
            svc = self.daemon.service

            def job():
                out = []
                for path, kind in ((self.daemon.conf, "clamd"), (freshclam_conf_path(), "freshclam")):
                    if os.path.exists(path):
                        out.append(fix_conf_file(self.priv, path, kind, svc)[1])
                if svc:
                    self.daemon.restart() if self.daemon.is_active() else None
                return out
            self.run_task(job, lambda res, exc: (self.log_setup("\n".join(res) if res else str(exc)),
                                                 self.refresh_setup()))

        def fix_selinux(self):
            if not self.require_priv():
                return
            self.run_task(lambda: self.priv.run(["setsebool", "-P", "antivirus_can_scan_system", "1"], timeout=300),
                          lambda res, exc: (self.log_setup("setsebool: " + ("ok" if res and res[0] == 0
                                                                         else (res[2] if res else str(exc)))),
                                            self.refresh_setup()))

        def update_now(self):
            if not self.require_priv():
                return
            self.btn_update.setEnabled(False)
            self.db_lbl.setText("Updating... (progress is in the console window)")
            self.show_console()
            self.console.line("$ sudo freshclam")
            fresh = which("freshclam") or "freshclam"

            def done(rc, exc):
                self.btn_update.setEnabled(True)
                self.console.clear_live()
                if exc is not None:
                    self.log_setup(f"Update failed: {exc}")
                else:
                    self.log_setup("Signature update finished." if rc == 0
                                   else f"Signature update failed (exit code {rc}).")
                self.run_task(database_version, lambda v, e: (self.db_lbl.setText("Installed: " + (v or "unknown")),
                                                              self.statusBar().showMessage(f"Signatures: {v}")))
            self.run_task(lambda: stream_command(self.priv, [fresh], self.console_event.emit), done)

        # ---- window ---------------------------------------------------------------------------------
        def closeEvent(self, event):
            if self.engine and not self.engine.finished:
                if W.QMessageBox.question(self, "Scan running", "A scan is still running. Cancel it and quit?") != SB.Yes:
                    event.ignore()
                    return
                self.engine.cancel()
                deadline = time.time() + 20
                while not self.engine.finished and time.time() < deadline:
                    QtWidgets.QApplication.processEvents()
                    time.sleep(0.1)
            self.release_sleep_blocks()
            for pane in self.panes:
                if pane.win:
                    pane.win.close()
            self.console.close()
            self.shutdown()
            event.accept()


# ----------------------------------------------------------------------------------------------
# entry point
# ----------------------------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="ClamAV Suite")
    ap.add_argument("--headless", action="store_true", help="scan without a window (needs root)")
    ap.add_argument("--profile", default="home", help="full, home, quick or custom (headless)")
    ap.add_argument("--engine", default="combined", choices=["combined", "clamd", "clamscan"])
    ap.add_argument("--jobs", type=int, default=0, help="parallel workers, at most the number of CPU threads (0 = 80%% of the threads)")
    ap.add_argument("--no-update", action="store_true")
    ap.add_argument("--no-quarantine", action="store_true")
    ap.add_argument("--config", default=None)
    args, _ = ap.parse_known_args()
    if args.headless:
        sys.exit(run_headless(args))
    if not HAVE_QT:
        print("PyQt6 is required for the GUI:  sudo dnf install python3-pyqt6", file=sys.stderr)
        sys.exit(1)
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("ClamAV Suite")
    win = MainWindow(args.config)
    win.show()
    app.aboutToQuit.connect(win.shutdown)
    code = app.exec()
    win.shutdown()
    del win                                  # widgets go before the application object
    app.processEvents()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)                           # skips the interpreter's own teardown, which crashed PyQt at exit


if __name__ == "__main__":
    main()
