#!/usr/bin/env python3
"""
RAR archiver / extractor GUI for KDE.

Two tabs: create archives and extract them. The actual rar run happens in
Konsole (passwords are prompted there, never stored). Requires: konsole and
PyQt6 or PySide6  (sudo dnf install python3-pyqt6). If rar is missing, the
script offers to install it from the official rarlab.com tarball.

Command line: .rar files given as arguments open the Extract tab; any other
files/folders open the Create tab.
"""
import html
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

try:
    from PyQt6 import QtCore as C, QtWidgets as W
except ImportError:
    try:
        from PySide6 import QtCore as C, QtWidgets as W
    except ImportError:
        sys.exit("PyQt6 or PySide6 not found. Install with: sudo dnf install python3-pyqt6")

RARLAB_URL = "https://www.rarlab.com/download.htm"
RAR_TARBALL = "rarlinux-x64-<version>.tar.gz"

COMPRESSION = [
    ("Store (no compression)", "0"),
    ("Fastest", "1"),
    ("Fast", "2"),
    ("Normal", "3"),
    ("Good", "4"),
    ("Best", "5"),
]
DICTIONARY = [
    ("128 KB", "128k"), ("256 KB", "256k"), ("512 KB", "512k"),
    ("1 MB", "1m"), ("2 MB", "2m"), ("4 MB", "4m"), ("8 MB", "8m"),
    ("16 MB", "16m"), ("32 MB", "32m"), ("64 MB", "64m"), ("128 MB", "128m"),
    ("256 MB", "256m"), ("512 MB", "512m"), ("1 GB", "1g"),
]
OVERWRITE = [
    ("Ask each time", ""),
    ("Overwrite", "-o+"),
    ("Skip existing", "-o-"),
    ("Rename (automatic)", "-or"),
]

# Defaults
DEF_COMPRESSION = "3"      # Normal
DEF_DICTIONARY = "32m"
DEF_RECOVERY = 20          # percent
DEF_VOLUME_MB = 1950
DEF_EXTRACT_MODE = "here"  # "here", "folder" or "custom"
DEF_EXTRACT_PASSWORD = True

RAR_BIN = None             # absolute path of rar, set in main()


# ---------------------------------------------------------------- helpers ---
def q(s):
    return shlex.quote(s)


def bash_array(name, values):
    return f"{name}=(" + " ".join(q(v) for v in values) + ")"


HEADER = ["#!/usr/bin/env bash", "trap 'rm -f -- \"$0\"' EXIT"]


def write_script(script):
    fd, path = tempfile.mkstemp(prefix="rar-gui-", suffix=".sh")
    with os.fdopen(fd, "w") as f:
        f.write(script)
    os.chmod(path, 0o700)
    return path


def launch_in_konsole(script):
    """Run a generated bash script in a new Konsole window that stays open."""
    path = write_script(script)
    subprocess.Popen(["konsole", "--hold", "-e", "bash", path], start_new_session=True)


def existing_outputs(out_path):
    """The archive itself plus any <name>.partN.rar volumes."""
    d, f = os.path.split(out_path)
    base = f[:-4] if f.lower().endswith(".rar") else f
    pat = re.compile("^" + re.escape(base) + r"\.part\d+\.rar$")
    hits = [out_path] if os.path.exists(out_path) else []
    try:
        hits += [os.path.join(d, n) for n in os.listdir(d) if pat.match(n)]
    except OSError:
        pass
    return hits


def per_file_jobs(items, out_override):
    """One job per file: (source_dir, file_name, output_path). Subfolders are skipped."""
    jobs, seen, skipped = [], set(), 0

    def add(src_dir, name):
        nonlocal skipped
        if (src_dir, name) in seen:
            return
        seen.add((src_dir, name))
        out = os.path.join(out_override or src_dir, name + ".rar")
        if existing_outputs(out):
            skipped += 1
        else:
            jobs.append((src_dir, name, out))

    for it in items:
        if os.path.isdir(it):
            try:
                entries = sorted(os.scandir(it), key=lambda e: e.name.lower())
            except OSError:
                continue
            for e in entries:
                if e.is_file() and not e.name.lower().endswith(".rar"):
                    add(it, e.name)
        elif os.path.isfile(it):
            add(os.path.dirname(it), os.path.basename(it))
    return jobs, skipped


# ------------------------------------------------------- create: scripts ---
def single_script(opts, pwflag, parent, archive, names):
    lines = HEADER + [
        f"RAR={q(RAR_BIN)}",
        bash_array("OPTS", opts + ([pwflag] if pwflag else [])),
        bash_array("NAMES", names),
        f"ARCHIVE={q(archive)}",
        f"cd -- {q(parent)} || {{ echo 'Cannot enter source folder'; exit 1; }}",
        '"$RAR" a "${OPTS[@]}" -- "$ARCHIVE" "${NAMES[@]}"',
        "rc=$?",
        "echo",
        'if [ $rc -eq 0 ]; then echo "Archive created: $ARCHIVE"; else echo "rar failed (exit $rc)"; fi',
    ]
    return "\n".join(lines) + "\n"


PER_FILE_BODY = r'''
PW=""
if [ -n "$PWFLAG" ]; then
    read -rsp "Archive password: " PW; echo
    read -rsp "Confirm password: " PW2; echo
    [ -n "$PW" ] || { echo "Password cannot be empty."; exit 1; }
    [ "$PW" = "$PW2" ] || { echo "Passwords do not match."; exit 1; }
    unset PW2
fi

ok=0; fail=0
for i in "${!NAMES[@]}"; do
    out=${OUTS[$i]}
    if [ -e "$out" ]; then
        echo "SKIP (already exists): $out"
        skip=$((skip + 1))
        continue
    fi
    pwopt=()
    if [ -n "$PWFLAG" ]; then pwopt=("$PWFLAG$PW"); fi
    if ( cd -- "${SRC[$i]}" && "$RAR" a "${OPTS[@]}" "${pwopt[@]}" -- "$out" "${NAMES[$i]}" >/dev/null ); then
        echo "OK: $out"
        ok=$((ok + 1))
    else
        echo "FAILED: ${NAMES[$i]}"
        fail=$((fail + 1))
    fi
done
unset PW

echo
echo "Done. Created: $ok  Failed: $fail  Skipped: $skip"
'''


def per_file_script(opts, pwflag, jobs, skipped):
    lines = HEADER + [
        f"RAR={q(RAR_BIN)}",
        bash_array("OPTS", opts),
        f"PWFLAG={q(pwflag)}",
        bash_array("SRC", [j[0] for j in jobs]),
        bash_array("NAMES", [j[1] for j in jobs]),
        bash_array("OUTS", [j[2] for j in jobs]),
        f"skip={skipped}",
    ]
    return "\n".join(lines) + "\n" + PER_FILE_BODY


# ----------------------------------------------------- extract: helpers ---
VOL_RE = re.compile(r"^(?P<base>.*)\.part(?P<num>\d+)\.rar$", re.I)


def first_volume(path):
    """Picking name.part3.rar extracts the whole set, so use name.part1.rar."""
    d, f = os.path.split(path)
    m = VOL_RE.match(f)
    if m and int(m.group("num")) > 1:
        first = f"{m.group('base')}.part{1:0{len(m.group('num'))}d}.rar"
        if os.path.isfile(os.path.join(d, first)):
            return os.path.join(d, first)
    return path


def archive_stem(path):
    """Folder name for 'extract to folder named after the archive'."""
    f = os.path.basename(path)
    m = VOL_RE.match(f)
    if m:
        stem = m.group("base")
    else:
        stem = f[:-4] if f.lower().endswith(".rar") else f
    return stem or "extracted"


def extract_dest(archive, mode, custom):
    if mode == "here":
        dest = os.path.dirname(archive)
    elif mode == "folder":
        dest = os.path.join(os.path.dirname(archive), archive_stem(archive))
    else:
        dest = custom
    return os.path.normpath(dest)


EXTRACT_BODY = r'''
PW=""
if [ -n "$ASKPW" ]; then
    read -rsp "Archive password (used for all archives, empty = let rar ask): " PW; echo
fi

ok=0; warn=0; fail=0
for i in "${!ARCS[@]}"; do
    arc=${ARCS[$i]}; dest=${DESTS[$i]}
    echo
    echo "=== $arc"
    echo "    -> $dest/"
    pwopt=()
    if [ -n "$PW" ]; then pwopt=("-p$PW"); fi
    if ! mkdir -p -- "$dest"; then
        echo "FAILED: cannot create $dest"
        fail=$((fail + 1))
        continue
    fi
    "$RAR" x "${OPTS[@]}" "${pwopt[@]}" -- "$arc" "$dest/"
    rc=$?
    case $rc in
        0) echo "OK"; ok=$((ok + 1)) ;;
        1) echo "DONE WITH WARNINGS (exit 1)"; warn=$((warn + 1)) ;;
        *) echo "FAILED (exit $rc)"; fail=$((fail + 1)) ;;
    esac
done
unset PW

echo
echo "Done. OK: $ok  Warnings: $warn  Failed: $fail"
'''


def extract_script(opts, ask_pw, jobs):
    lines = HEADER + [
        f"RAR={q(RAR_BIN)}",
        bash_array("OPTS", opts),
        f"ASKPW={q('1' if ask_pw else '')}",
        bash_array("ARCS", [j[0] for j in jobs]),
        bash_array("DESTS", [j[1] for j in jobs]),
    ]
    return "\n".join(lines) + "\n" + EXTRACT_BODY


# ------------------------------------------------------- rar installation ---
def downloads_dir():
    d = C.QStandardPaths.writableLocation(C.QStandardPaths.StandardLocation.DownloadLocation)
    return d if d and os.path.isdir(d) else os.path.expanduser("~")


def validate_rar_tarball(path):
    """Return an error string, or None if the file looks like RAR for Linux."""
    try:
        with tarfile.open(path, "r:gz") as tf:
            names = [os.path.normpath(n) for n in tf.getnames()]
    except (tarfile.TarError, OSError) as e:
        return f"That file can't be read as a .tar.gz archive:\n{e}"
    bad = [n for n in names if os.path.isabs(n) or n.split(os.sep)[0] != "rar"]
    if bad or "rar/rar" not in names:
        return ("That doesn't look like the RAR for Linux download.\n"
                f"Pick the {RAR_TARBALL} file from rarlab.com.")
    return None


def extract_tarball(path, dest):
    with tarfile.open(path, "r:gz") as tf:
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, filter="data")
        else:
            if any(m.issym() or m.islnk() or m.isdev() for m in tf.getmembers()):
                raise tarfile.TarError("unexpected links or device files in archive")
            tf.extractall(dest)


def install_script(src):
    # Copy the files directly (same places as RARLAB's makefile), so `make` isn't needed.
    lines = HEADER + [
        f"cd -- {q(src)} || exit 1",
        'echo "Installing RAR (sudo password required)..."',
        "echo",
        "sudo sh -e -c '",
        "  install -Dm755 rar /usr/local/bin/rar",
        "  if [ -f unrar ]; then install -Dm755 unrar /usr/local/bin/unrar; fi",
        "  if [ -f default.sfx ]; then install -Dm755 default.sfx /usr/local/lib/default.sfx; fi",
        "  if [ -f rarfiles.lst ] && [ ! -e /etc/rarfiles.lst ]; then install -Dm644 rarfiles.lst /etc/rarfiles.lst; fi",
        "'",
        "rc=$?",
        "echo",
        'if [ $rc -eq 0 ]; then echo "RAR installed."; else echo "Installation failed (exit $rc)."; fi',
        'read -rp "Press Enter to close..."',
    ]
    return "\n".join(lines) + "\n"


def install_rar():
    """Guide the user through installing rar from the rarlab tarball."""
    box = W.QMessageBox()
    box.setIcon(W.QMessageBox.Icon.Warning)
    box.setWindowTitle("RAR Archiver")
    box.setTextFormat(C.Qt.TextFormat.RichText)
    box.setTextInteractionFlags(C.Qt.TextInteractionFlag.TextBrowserInteraction)
    box.setText(
        "<b>rar was not found on this system.</b><br><br>"
        f"Download <b>{html.escape(RAR_TARBALL)}</b> (RAR for Linux, x64) from:<br>"
        f'<a href="{RARLAB_URL}">{RARLAB_URL}</a><br><br>'
        "Then click OK and select the downloaded file. It will be installed for you "
        "(you'll be asked for your sudo password in a terminal)."
    )
    box.setStandardButtons(W.QMessageBox.StandardButton.Ok | W.QMessageBox.StandardButton.Cancel)
    if box.exec() != W.QMessageBox.StandardButton.Ok:
        return False

    while True:
        path, _ = W.QFileDialog.getOpenFileName(
            None, f"Select {RAR_TARBALL}", downloads_dir(),
            "RAR for Linux (rarlinux-*.tar.gz);;All files (*)")
        if not path:
            return False
        err = validate_rar_tarball(path)
        if not err:
            break
        W.QMessageBox.warning(None, "RAR Archiver", err)

    work = tempfile.mkdtemp(prefix="rar-install-")
    try:
        extract_tarball(path, work)
        script = write_script(install_script(os.path.join(work, "rar")))
        # --nofork: wait here until the terminal window is closed.
        subprocess.run(["konsole", "--nofork", "-e", "bash", script])
    except (OSError, tarfile.TarError) as e:
        W.QMessageBox.critical(None, "RAR Archiver", f"Installation failed:\n{e}")
        return False
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return shutil.which("rar") is not None


# ----------------------------------------------------------- create page ---
class CreatePage(W.QWidget):
    def __init__(self):
        super().__init__()
        self.items = []
        self.last_dir = os.path.expanduser("~")
        self.name_manual = False
        self.dir_manual = False

        root = W.QVBoxLayout(self)

        # --- items
        g_items = W.QGroupBox("Items to archive")
        l_items = W.QVBoxLayout(g_items)
        self.listw = W.QListWidget()
        self.listw.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.listw.setMinimumHeight(130)
        l_items.addWidget(self.listw)
        row = W.QHBoxLayout()
        for text, fn in (
            ("Add folder(s)…", self.add_folders),
            ("Add files…", self.add_files),
            ("Remove selected", self.remove_selected),
            ("Clear", self.clear_items),
        ):
            b = W.QPushButton(text)
            b.clicked.connect(lambda checked=False, f=fn: f())
            row.addWidget(b)
        l_items.addLayout(row)
        root.addWidget(g_items)

        # --- output
        g_out = W.QGroupBox("Output")
        f_out = W.QFormLayout(g_out)
        self.per_file = W.QCheckBox("Separate RAR for each file inside the selected folder(s)")
        self.per_file.setToolTip("Off: everything goes into one RAR.\n"
                                 "On: every file directly inside each selected folder gets its own RAR.\n"
                                 "Subfolders and existing .rar files are skipped.")
        self.per_file.toggled.connect(self.refresh_auto)
        f_out.addRow(self.per_file)
        self.name_edit = W.QLineEdit()
        self.name_edit.textEdited.connect(self.on_name_edited)
        f_out.addRow("Archive name:", self.name_edit)
        dir_row = W.QHBoxLayout()
        self.outdir_edit = W.QLineEdit()
        self.outdir_edit.setPlaceholderText("Default: next to the selected item(s)")
        self.outdir_edit.textEdited.connect(self.on_dir_edited)
        browse = W.QPushButton("Browse…")
        browse.clicked.connect(lambda checked=False: self.browse_out())
        dir_row.addWidget(self.outdir_edit)
        dir_row.addWidget(browse)
        f_out.addRow("Save in:", dir_row)
        root.addWidget(g_out)

        # --- options
        g_opt = W.QGroupBox("Options")
        f_opt = W.QFormLayout(g_opt)
        self.comp = W.QComboBox()
        for label, val in COMPRESSION:
            self.comp.addItem(label, val)
        self.comp.setCurrentIndex(self.comp.findData(DEF_COMPRESSION))
        self.comp.currentIndexChanged.connect(self.on_comp_changed)
        f_opt.addRow("Compression:", self.comp)

        self.dict = W.QComboBox()
        for label, val in DICTIONARY:
            self.dict.addItem(label, val)
        self.dict.setCurrentIndex(self.dict.findData(DEF_DICTIONARY))
        f_opt.addRow("Dictionary size:", self.dict)

        self.rr = W.QSpinBox()
        self.rr.setRange(0, 100)
        self.rr.setSuffix(" %")
        self.rr.setSpecialValueText("Off")
        self.rr.setValue(DEF_RECOVERY)
        f_opt.addRow("Recovery record:", self.rr)

        self.vol = W.QSpinBox()
        self.vol.setRange(0, 10_000_000)
        self.vol.setSuffix(" MB")
        self.vol.setSpecialValueText("Off")
        self.vol.setValue(DEF_VOLUME_MB)
        f_opt.addRow("Split to volumes:", self.vol)

        grid = W.QGridLayout()
        self.pw = W.QCheckBox("Password")
        self.pw.setChecked(True)
        self.pw.toggled.connect(self.on_pw_toggled)
        self.enc_names = W.QCheckBox("Encrypt file names")
        self.enc_names.setChecked(True)
        self.solid = W.QCheckBox("Create solid archive")
        self.b2 = W.QCheckBox("BLAKE2 file checksum")
        self.b2.setChecked(True)
        grid.addWidget(self.pw, 0, 0)
        grid.addWidget(self.enc_names, 0, 1)
        grid.addWidget(self.solid, 1, 0)
        grid.addWidget(self.b2, 1, 1)
        f_opt.addRow(grid)
        root.addWidget(g_opt)

        # --- buttons
        btns = W.QHBoxLayout()
        btns.addStretch(1)
        cancel = W.QPushButton("Cancel")
        cancel.clicked.connect(lambda checked=False: self.window().close())
        self.go = W.QPushButton("Create archive")
        self.go.setDefault(True)
        self.go.clicked.connect(lambda checked=False: self.create())
        btns.addWidget(cancel)
        btns.addWidget(self.go)
        root.addLayout(btns)

        self.on_comp_changed()

    # ---- item list
    def add_paths(self, paths):
        for p in paths:
            p = os.path.abspath(p)
            if p not in self.items:
                self.items.append(p)
                self.listw.addItem(p + ("/" if os.path.isdir(p) else ""))
        if paths:
            self.last_dir = os.path.dirname(os.path.abspath(paths[0]))
        self.refresh_auto()

    def add_folders(self):
        # Qt's own dialog (not the native KDE one) so files stay visible,
        # with multi-select enabled so several folders can be picked at once.
        dlg = W.QFileDialog(self, "Select folder(s) to archive", self.last_dir)
        dlg.setFileMode(W.QFileDialog.FileMode.Directory)
        dlg.setOption(W.QFileDialog.Option.DontUseNativeDialog, True)
        for view in dlg.findChildren(W.QListView) + dlg.findChildren(W.QTreeView):
            view.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
        if dlg.exec():
            self.add_paths(dlg.selectedFiles())

    def add_files(self):
        paths, _ = W.QFileDialog.getOpenFileNames(self, "Select files to archive", self.last_dir)
        if paths:
            self.add_paths(paths)

    def remove_selected(self):
        rows = sorted({self.listw.row(i) for i in self.listw.selectedItems()}, reverse=True)
        for r in rows:
            del self.items[r]
            self.listw.takeItem(r)
        self.refresh_auto()

    def clear_items(self):
        self.items.clear()
        self.listw.clear()
        self.refresh_auto()

    # ---- auto defaults
    def on_name_edited(self, text):
        self.name_manual = bool(text.strip())
        if not self.name_manual:
            self.refresh_auto()

    def on_dir_edited(self, text):
        self.dir_manual = bool(text.strip())
        if not self.dir_manual:
            self.refresh_auto()

    def refresh_auto(self, *_):
        per_file = self.per_file.isChecked()
        if not self.name_manual:
            if len(self.items) == 1:
                p = self.items[0]
                base = os.path.basename(p)
                self.name_edit.setText(base if os.path.isdir(p) else os.path.splitext(base)[0])
            else:
                self.name_edit.setText("Archive" if self.items else "")
        if not self.dir_manual:
            # Single archive: folder that contains the selection.
            # Separate mode: left empty = each archive next to its own file.
            if self.items and not per_file:
                self.outdir_edit.setText(os.path.dirname(self.items[0]))
            else:
                self.outdir_edit.setText("")
        self.name_edit.setEnabled(not per_file)

    def browse_out(self):
        d = W.QFileDialog.getExistingDirectory(
            self, "Save archives in", self.outdir_edit.text().strip() or self.last_dir)
        if d:
            self.outdir_edit.setText(d)
            self.dir_manual = True

    # ---- option interplay
    def on_comp_changed(self, *_):
        store = self.comp.currentData() == "0"
        self.dict.setEnabled(not store)
        self.solid.setEnabled(not store)

    def on_pw_toggled(self, checked):
        self.enc_names.setEnabled(checked)

    # ---- run
    def build_opts(self):
        level = self.comp.currentData()
        opts = [f"-m{level}"]
        if level != "0":
            opts.append(f"-md{self.dict.currentData()}")
            if self.solid.isChecked():
                opts.append("-s")
        if self.rr.value():
            opts.append(f"-rr{self.rr.value()}")
        if self.vol.value():
            opts.append(f"-v{self.vol.value()}m")
        if self.b2.isChecked():
            opts.append("-htb")
        if not self.pw.isChecked():
            pwflag = ""
        else:
            pwflag = "-hp" if self.enc_names.isChecked() else "-p"
        return opts, pwflag

    def error(self, msg):
        W.QMessageBox.warning(self, "RAR Archiver", msg)

    def create(self):
        if not self.items:
            self.error("Add at least one file or folder first.")
            return
        opts, pwflag = self.build_opts()
        if self.per_file.isChecked():
            script = self.prepare_per_file(opts, pwflag)
        else:
            script = self.prepare_single(opts, pwflag)
        if script:
            launch_in_konsole(script)
            self.window().close()

    def prepare_single(self, opts, pwflag):
        parent = os.path.dirname(self.items[0])
        if any(os.path.dirname(p) != parent for p in self.items):
            self.error("All items must be in the same parent directory so the stored "
                       "paths stay relative.\nRun it again for items in other locations.")
            return None
        base = self.name_edit.text().strip()
        if base.lower().endswith(".rar"):
            base = base[:-4]
        if not base or "/" in base:
            self.error("Enter a valid archive name (no slashes).")
            return None
        outdir = os.path.abspath(os.path.expanduser(self.outdir_edit.text().strip() or parent))
        try:
            os.makedirs(outdir, exist_ok=True)
        except OSError as e:
            self.error(f"Cannot create {outdir}:\n{e}")
            return None
        archive = os.path.join(outdir, base + ".rar")
        hits = existing_outputs(archive)
        if hits:
            extra = "" if len(hits) == 1 else f" (+ {len(hits) - 1} volume files)"
            ans = W.QMessageBox.question(
                self, "Overwrite?", f"{archive}{extra}\nalready exists. Overwrite it?")
            if ans != W.QMessageBox.StandardButton.Yes:
                return None
            for h in hits:
                try:
                    os.remove(h)
                except OSError as e:
                    self.error(f"Cannot delete {h}:\n{e}")
                    return None
        names = [os.path.basename(p) for p in self.items]
        return single_script(opts, pwflag, parent, archive, names)

    def prepare_per_file(self, opts, pwflag):
        override = None
        if self.dir_manual and self.outdir_edit.text().strip():
            override = os.path.abspath(os.path.expanduser(self.outdir_edit.text().strip()))
            try:
                os.makedirs(override, exist_ok=True)
            except OSError as e:
                self.error(f"Cannot create {override}:\n{e}")
                return None
        jobs, skipped = per_file_jobs(self.items, override)
        if not jobs:
            extra = f" ({skipped} already have archives)" if skipped else ""
            self.error("No files to archive" + extra + ".")
            return None
        return per_file_script(opts, pwflag, jobs, skipped)


# ---------------------------------------------------------- extract page ---
class ExtractPage(W.QWidget):
    def __init__(self):
        super().__init__()
        self.archives = []
        self.last_dir = os.path.expanduser("~")

        root = W.QVBoxLayout(self)

        # --- archives
        g_arc = W.QGroupBox("Archives to extract")
        l_arc = W.QVBoxLayout(g_arc)
        self.listw = W.QListWidget()
        self.listw.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.listw.setMinimumHeight(130)
        l_arc.addWidget(self.listw)
        row = W.QHBoxLayout()
        for text, fn in (
            ("Add archive(s)…", self.add_archives),
            ("Remove selected", self.remove_selected),
            ("Clear", self.clear_items),
        ):
            b = W.QPushButton(text)
            b.clicked.connect(lambda checked=False, f=fn: f())
            row.addWidget(b)
        l_arc.addLayout(row)
        root.addWidget(g_arc)

        # --- destination
        g_dest = W.QGroupBox("Destination")
        l_dest = W.QVBoxLayout(g_dest)
        self.r_here = W.QRadioButton("Extract here (same folder as each archive)")
        self.r_folder = W.QRadioButton("Extract to a folder named after the archive")
        self.r_custom = W.QRadioButton("Extract to:")
        {"here": self.r_here, "folder": self.r_folder, "custom": self.r_custom}[DEF_EXTRACT_MODE].setChecked(True)
        l_dest.addWidget(self.r_here)
        l_dest.addWidget(self.r_folder)
        custom_row = W.QHBoxLayout()
        self.dest_edit = W.QLineEdit()
        self.dest_edit.setPlaceholderText("Choose a folder…")
        self.dest_browse = W.QPushButton("Browse…")
        self.dest_browse.clicked.connect(lambda checked=False: self.browse_dest())
        custom_row.addWidget(self.r_custom)
        custom_row.addWidget(self.dest_edit, 1)
        custom_row.addWidget(self.dest_browse)
        l_dest.addLayout(custom_row)
        self.preview = W.QLabel()
        self.preview.setWordWrap(True)
        self.preview.setTextInteractionFlags(C.Qt.TextInteractionFlag.TextSelectableByMouse)
        l_dest.addWidget(self.preview)
        root.addWidget(g_dest)

        for r in (self.r_here, self.r_folder, self.r_custom):
            r.toggled.connect(self.on_dest_changed)
        self.dest_edit.textChanged.connect(self.on_dest_changed)

        # --- options
        g_opt = W.QGroupBox("Options")
        f_opt = W.QFormLayout(g_opt)
        self.overwrite = W.QComboBox()
        for label, val in OVERWRITE:
            self.overwrite.addItem(label, val)
        f_opt.addRow("If a file already exists:", self.overwrite)
        self.pw = W.QCheckBox("Password-protected (ask once for all archives)")
        self.pw.setChecked(DEF_EXTRACT_PASSWORD)
        self.pw.setToolTip("The password is typed in the terminal and used for every archive.\n"
                           "Untick it to let rar ask separately for each encrypted archive.")
        f_opt.addRow(self.pw)
        root.addWidget(g_opt)

        # --- buttons
        btns = W.QHBoxLayout()
        btns.addStretch(1)
        cancel = W.QPushButton("Cancel")
        cancel.clicked.connect(lambda checked=False: self.window().close())
        self.go = W.QPushButton("Extract")
        self.go.setDefault(True)
        self.go.clicked.connect(lambda checked=False: self.extract())
        btns.addWidget(cancel)
        btns.addWidget(self.go)
        root.addLayout(btns)

        self.on_dest_changed()

    # ---- archive list
    def add_paths(self, paths):
        rejected = []
        for p in paths:
            p = first_volume(os.path.abspath(p))
            if not p.lower().endswith(".rar"):
                rejected.append(os.path.basename(p))
                continue
            if p not in self.archives:
                self.archives.append(p)
                self.listw.addItem(p)
        if paths:
            self.last_dir = os.path.dirname(os.path.abspath(paths[0]))
        if rejected:
            W.QMessageBox.warning(
                self, "RAR Archiver",
                "Only .rar files can be added (for split archives pick the first volume, "
                ".part1.rar). Skipped:\n" + "\n".join(rejected))
        self.on_dest_changed()

    def add_archives(self):
        paths, _ = W.QFileDialog.getOpenFileNames(
            self, "Select RAR archive(s)", self.last_dir, "RAR archives (*.rar);;All files (*)")
        if paths:
            self.add_paths(paths)

    def remove_selected(self):
        rows = sorted({self.listw.row(i) for i in self.listw.selectedItems()}, reverse=True)
        for r in rows:
            del self.archives[r]
            self.listw.takeItem(r)
        self.on_dest_changed()

    def clear_items(self):
        self.archives.clear()
        self.listw.clear()
        self.on_dest_changed()

    # ---- destination
    def mode(self):
        if self.r_folder.isChecked():
            return "folder"
        if self.r_custom.isChecked():
            return "custom"
        return "here"

    def custom_path(self):
        t = self.dest_edit.text().strip()
        return os.path.abspath(os.path.expanduser(t)) if t else ""

    def browse_dest(self):
        start = self.dest_edit.text().strip() or self.last_dir
        d = W.QFileDialog.getExistingDirectory(self, "Extract to", start)
        if d:
            self.dest_edit.setText(d)
            self.r_custom.setChecked(True)

    def on_dest_changed(self, *_):
        custom = self.mode() == "custom"
        self.dest_edit.setEnabled(custom)
        self.dest_browse.setEnabled(custom)
        if not self.archives:
            self.preview.setText("")
            return
        if custom and not self.custom_path():
            self.preview.setText("")
            return
        first = extract_dest(self.archives[0], self.mode(), self.custom_path())
        more = len(self.archives) - 1
        suffix = f"  (+ {more} more archive{'s' if more != 1 else ''})" if more else ""
        self.preview.setText(f"→ {first}/{suffix}")

    # ---- run
    def error(self, msg):
        W.QMessageBox.warning(self, "RAR Archiver", msg)

    def extract(self):
        if not self.archives:
            self.error("Add at least one archive first.")
            return
        mode = self.mode()
        custom = self.custom_path()
        if mode == "custom" and not custom:
            self.error("Choose a destination folder.")
            return
        missing = [a for a in self.archives if not os.path.isfile(a)]
        if missing:
            self.error("These archives no longer exist:\n" + "\n".join(missing))
            return
        jobs = [(a, extract_dest(a, mode, custom)) for a in self.archives]
        opts = [o for o in (self.overwrite.currentData(),) if o]
        launch_in_konsole(extract_script(opts, self.pw.isChecked(), jobs))
        self.window().close()


# ----------------------------------------------------------------- window ---
class Window(W.QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("RAR Archiver")
        self.setMinimumWidth(660)
        lay = W.QVBoxLayout(self)
        self.tabs = W.QTabWidget()
        self.create_page = CreatePage()
        self.extract_page = ExtractPage()
        self.tabs.addTab(self.create_page, "Create archive")
        self.tabs.addTab(self.extract_page, "Extract")
        lay.addWidget(self.tabs)

    def open_paths(self, paths):
        """Command-line paths: .rar files go to Extract, everything else to Create."""
        rars = [p for p in paths if os.path.isfile(p) and p.lower().endswith(".rar")]
        others = [p for p in paths if os.path.exists(p) and p not in rars]
        if others:
            self.create_page.add_paths(others)
        if rars:
            self.extract_page.add_paths(rars)
            self.tabs.setCurrentWidget(self.extract_page)


def main():
    global RAR_BIN
    app = W.QApplication(sys.argv)
    if "/usr/local/bin" not in os.environ.get("PATH", "").split(":"):
        os.environ["PATH"] = os.environ.get("PATH", "") + ":/usr/local/bin"
    if not shutil.which("konsole"):
        W.QMessageBox.critical(None, "RAR Archiver",
                               "Not found in PATH: konsole\nInstall it with: sudo dnf install konsole")
        return 1
    if not shutil.which("rar"):
        if not install_rar():
            W.QMessageBox.critical(None, "RAR Archiver",
                                   "rar is not installed, so there is nothing to run.\n"
                                   "Start the script again to retry the installation.")
            return 1
    RAR_BIN = shutil.which("rar")
    win = Window()
    win.open_paths([os.path.abspath(a) for a in sys.argv[1:]])
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
