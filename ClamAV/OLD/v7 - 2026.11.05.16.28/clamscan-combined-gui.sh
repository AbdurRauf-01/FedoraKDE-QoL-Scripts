#!/usr/bin/env bash
# Combined ClamAV scan for KDE: clamd first (fast), then clamscan for the files clamd could not read.
# Phase 1: clamdscan through the daemon, parallel workers.
# Phase 2: clamscan (standalone, runs as root) for files that gave "no reply from clamd" or
#          "Can't access file": SELinux-protected system files and files locked by a running app.
# Needs: kdialog, qdbus, clamd, clamav, clamav-freshclam, sudo, konsole (console window)
# Options: --no-console   skip the console window
#          --jobs=N       force N parallel workers in phase 1

# --- console: re-launch inside a terminal window unless already in one ---
if [ ! -t 1 ] && [ -z "$CLAM_GUI_IN_TERM" ] && [ "$1" != "--no-console" ]; then
  export CLAM_GUI_IN_TERM=1
  SELF="$(readlink -f "$0")"
  if command -v konsole >/dev/null; then
    exec konsole --hold -e bash "$SELF" "$@"
  elif command -v xterm >/dev/null; then
    exec xterm -hold -e bash "$SELF" "$@"
  fi
fi

JOBS_OVERRIDE=""
for a in "$@"; do
  case "$a" in --jobs=*) JOBS_OVERRIDE="${a#--jobs=}" ;; esac
done
[[ "$JOBS_OVERRIDE" =~ ^[0-9]+$ ]] || JOBS_OVERRIDE=""

TITLE="ClamAV Combined Scan"
SERVICE="clamd@scan"
CONF="/etc/clamd.d/scan.conf"
LOG="$HOME/clamcombo_$(date +%Y%m%d%H%M%S).log"
SCAN_PID=""
STARTED=0
NEED_RESTART=0
USER_CANCELLED=0

if [ -t 1 ]; then
  RED=$'\033[1;31m'; GRN=$'\033[1;32m'; YEL=$'\033[1;33m'; RST=$'\033[0m'
else
  RED=""; GRN=""; YEL=""; RST=""
fi
say() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }

# --- dependency checks ---
for c in kdialog clamdscan clamscan freshclam sudo stdbuf systemctl find split xargs comm; do
  command -v "$c" >/dev/null || { say "Missing: $c"; exit 1; }
done
[ -f "$CONF" ] || { kdialog --error "$CONF not found.\nInstall the daemon: sudo dnf install clamd"; exit 1; }
QDBUS=""
for q in qdbus6 qdbus-qt6 qdbus qdbus-qt5; do
  command -v "$q" >/dev/null && { QDBUS="$q"; break; }
done
[ -z "$QDBUS" ] && { kdialog --error "qdbus not found (try: sudo dnf install qt6-qttools)"; exit 1; }

# --- sudo password dialog ---
# The password is piped to every sudo call (works when launched from a .desktop file).
# It lives only in this script's memory.
say "Waiting for sudo password (dialog)..."
PW="$(kdialog --title "$TITLE" --password "Enter your sudo password to start the scan:")" || exit 0
rsudo() { printf '%s\n' "$PW" | sudo -S -p '' "$@"; }
if ! rsudo -v 2>/dev/null; then
  say "Wrong password."
  kdialog --title "$TITLE" --error "Wrong password."
  exit 1
fi

# all work files live in one private folder (root workers can write into it, unlike a sticky /tmp)
WORK="$(mktemp -d /tmp/clamcombo.XXXXXX)"
TAG="${WORK##*/}"
PAT="${TAG%?}[${TAG: -1}]"    # matches the work folder name, not pkill's own command line
OUT1="$WORK/out1"; ERR1="$WORK/err1"; RCF1="$WORK/rc1"
OUT2="$WORK/out2"; ERR2="$WORK/err2"; RCF2="$WORK/rc2"
LIST="$WORK/list"; FRESH="$WORK/fresh"; RETRY="$WORK/retry"; DONE="$WORK/done"
REMAIN="$WORK/remain"; ALL="$WORK/all"; CANCEL="$WORK/cancel"
: >"$OUT1"; : >"$ERR1"; : >"$RCF1"; : >"$OUT2"; : >"$ERR2"; : >"$RCF2"

# stop all scan workers (xargs, worker shells, scanners): they all carry the work folder name
stop_workers() {
  [ -n "$WORK" ] || return 0
  : >"$CANCEL"
  rsudo pkill -TERM -f "$PAT" 2>/dev/null
}

# stop clamd if this script owns it
stop_daemon() {
  if [ "$STARTED" -eq 1 ]; then
    say "Stopping clamd..."
    rsudo systemctl stop "$SERVICE" 2>/dev/null
    STARTED=0
  fi
}

dlg() { "$QDBUS" "$SVC" "$OBJ" "$@" >/dev/null 2>&1; }
cancelled() {
  local r
  r="$("$QDBUS" "$SVC" "$OBJ" org.kde.kdialog.ProgressDialog.wasCancelled 2>/dev/null)" || return 0
  [ "$r" = "true" ]
}

# progress loop for one phase: $1 pid, $2 output file, $3 total, $4 label
watch_phase() {
  local pid=$1 out=$2 total=$3 label=$4 count found pct cur text
  while kill -0 "$pid" 2>/dev/null; do
    if cancelled; then
      USER_CANCELLED=1
      stop_workers
      break
    fi
    count="$(wc -l <"$out")"
    found="$(grep -c ' FOUND$' "$out")"
    cur="$(tail -n 1 "$out" | cut -c1-90)"
    pct=$(( count * 100 / total )); [ "$pct" -gt 100 ] && pct=100
    text="$label   $count / $total files ($pct%)   Detections: $found"
    if [ "$found" -gt 0 ]; then
      text+=$'\n\nDETECTED:\n'"$(grep ' FOUND$' "$out" | tail -n 5 | cut -c1-110)"
    fi
    text+=$'\n\n'"$cur"
    dlg org.kde.kdialog.ProgressDialog.setLabelText "$text"
    dlg org.kde.kdialog.ProgressDialog.value "$count"
    [ -t 1 ] && printf '\r\033[K[%s] %s: %s / %s files (%s%%)  Detections: %s' \
      "$(date +%H:%M:%S)" "$label" "$count" "$total" "$pct" "$found"
    sleep 2
  done
  [ -t 1 ] && printf '\r\033[K'
}

cleanup() {
  trap - EXIT INT TERM HUP
  if [ -n "$SCAN_PID" ] && kill -0 "$SCAN_PID" 2>/dev/null; then
    stop_workers
    { wait "$SCAN_PID"; } 2>/dev/null
  fi
  stop_daemon
  dlg close
  rm -rf "$WORK"
  unset PW
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

# --- daemon config check (exclusions are applied to the file list, not in clamd) ---
MISSING=()
rsudo grep -q '^BytecodeTimeout' "$CONF" || MISSING+=("BytecodeTimeout 60000")
rsudo grep -q '^LocalSocket' "$CONF" || MISSING+=("LocalSocket /run/clamd.scan/clamd.sock")
HAS_EXAMPLE=0
rsudo grep -q '^Example' "$CONF" && HAS_EXAMPLE=1
DUP_SOCKET="$(rsudo grep -c '^LocalSocket' "$CONF")"

if [ "${#MISSING[@]}" -gt 0 ] || [ "$HAS_EXAMPLE" -eq 1 ] || [ "${DUP_SOCKET:-0}" -gt 1 ]; then
  MSG="$CONF needs changes for this scan:\n"
  [ "$HAS_EXAMPLE" -eq 1 ] && MSG+="\n- comment out the 'Example' line (clamd refuses to start with it)"
  [ "${DUP_SOCKET:-0}" -gt 1 ] && MSG+="\n- remove duplicate LocalSocket lines"
  for m in "${MISSING[@]}"; do MSG+="\n- add: $m"; done
  MSG+="\n\nApply them now?"
  say "$CONF needs changes (asking in a dialog)..."
  if kdialog --title "$TITLE" --yesno "$MSG"; then
    [ "$HAS_EXAMPLE" -eq 1 ] && rsudo sed -i 's/^Example/#Example/' "$CONF"
    if [ "${DUP_SOCKET:-0}" -gt 1 ]; then
      rsudo awk '/^LocalSocket/ { if (seen++) next } { print }' "$CONF" > "$FRESH" \
        && rsudo cp "$FRESH" "$CONF"
    fi
    if [ "${#MISSING[@]}" -gt 0 ]; then
      printf '%s\n' "${MISSING[@]}" > "$FRESH"
      rsudo bash -c 'cat "$1" >> "$2"' _ "$FRESH" "$CONF"
    fi
    NEED_RESTART=1
    say "Applied config changes."
  fi
fi

# autostart: clamd should only run while this script uses it
if [ "$(systemctl is-enabled "$SERVICE" 2>/dev/null)" = "enabled" ]; then
  if kdialog --title "$TITLE" --yesno "$SERVICE is set to start at boot.\n\nDisable autostart? This script starts clamd on demand and stops it after the scan."; then
    if rsudo systemctl disable "$SERVICE" >/dev/null 2>&1; then
      say "Disabled autostart for $SERVICE."
      STARTED=1
    else
      say "${YEL}Could not disable autostart for $SERVICE.${RST}"
    fi
  fi
fi

# --- progress dialog ---
REF="$(kdialog --title "$TITLE" --progressbar "Updating signatures..." 0)"
read -r SVC OBJ <<< "$REF"

# --- signatures (continues even if the update fails) ---
say "Updating signatures (freshclam)..."
T_START=$SECONDS
rsudo freshclam 2>&1 | tee "$FRESH"
FRESH_RC=${PIPESTATUS[0]}
T_UPDATED=$SECONDS
if [ "$FRESH_RC" -eq 0 ]; then
  say "Signature update OK."
else
  say "${YEL}Signature update failed or was skipped (exit $FRESH_RC); using the existing database.${RST}"
fi

# --- start, restart or reload clamd ---
dlg org.kde.kdialog.ProgressDialog.setLabelText "Starting clamd (loading signatures, this can take a minute)..."
if systemctl is-active --quiet "$SERVICE"; then
  if [ "$NEED_RESTART" -eq 1 ]; then
    say "Restarting $SERVICE (config changed)..."
    rsudo systemctl restart "$SERVICE"
  else
    say "$SERVICE already running; reloading signatures..."
    rsudo clamdscan -c "$CONF" --reload >/dev/null 2>&1
  fi
else
  say "Starting $SERVICE (loading signatures, can take a minute or two)..."
  rsudo systemctl start "$SERVICE" 2>/dev/null
  STARTED=1
fi

say "Waiting for clamd to answer..."
PING_OUT="$(rsudo clamdscan -c "$CONF" --ping 60:2 2>&1)"
if [ $? -ne 0 ]; then
  dlg close
  STATE="$(systemctl is-active "$SERVICE")"
  JOURNAL="$(rsudo journalctl -u "$SERVICE" -n 15 --no-pager 2>&1)"
  say "${RED}clamd did not come up (service state: $STATE).${RST}"
  stop_daemon
  kdialog --title "$TITLE" --detailederror \
    "clamdscan could not reach clamd (service state: $STATE)." \
    "ping output:"$'\n'"$PING_OUT"$'\n\n'"journal:"$'\n'"$JOURNAL"
  exit 1
fi
say "clamd is up."
T_DAEMON=$SECONDS

# --- file list (exclusions applied here) ---
say "Building file list..."
dlg org.kde.kdialog.ProgressDialog.setLabelText "Building file list..."
rsudo find / \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path /tmp \
  -o -path /mnt/F442690F4268D83E \) -prune -o -type f -print >"$LIST" 2>/dev/null
TOTAL="$(wc -l <"$LIST")"
if [ "${TOTAL:-0}" -eq 0 ]; then
  dlg close
  say "File list is empty, nothing to scan."
  stop_daemon
  kdialog --title "$TITLE" --error "File list is empty, nothing to scan."
  exit 1
fi
dlg org.kde.kdialog.ProgressDialog.maximum "$TOTAL"
T_LISTED=$SECONDS
say "File list: $TOTAL files."

# --- worker counts ---
NPROC="$(nproc 2>/dev/null || echo 1)"
JOBS="${JOBS_OVERRIDE:-$(( (NPROC * 80 + 50) / 100 ))}"
MAXT="$(rsudo grep -E '^MaxThreads' "$CONF" 2>/dev/null | awk 'NR==1{print $2}')"
[[ "$MAXT" =~ ^[0-9]+$ ]] || MAXT=10
[ "$JOBS" -gt "$MAXT" ] && JOBS="$MAXT"
[ "$JOBS" -lt 1 ] && JOBS=1
MEM_MB="$(awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null)"
MAX_BY_MEM=$(( ${MEM_MB:-4000} / 1800 ))      # ~1.8 GB per clamscan process
[ "$MAX_BY_MEM" -lt 1 ] && MAX_BY_MEM=1

# --- worker code (passed as an argument, so root never runs a user-writable script) ---
WORKER1='conf=$1; out=$2; err=$3; rcf=$4; flag=$5; chunk=$6
[ -e "$flag" ] && exit 0
: 2>/dev/null >>"$out" || { echo "worker cannot write to $out" >&2; : >"$flag"; exit 0; }
stdbuf -oL clamdscan -c "$conf" --fdpass --no-summary --file-list="$chunk" >>"$out" 2>>"$err"
echo $? >>"$rcf"'
WORKER2='out=$1; err=$2; rcf=$3; flag=$4; chunk=$5
[ -e "$flag" ] && exit 0
: 2>/dev/null >>"$out" || { echo "worker cannot write to $out" >&2; : >"$flag"; exit 0; }
stdbuf -oL clamscan --bytecode-timeout=60000 --no-summary --file-list="$chunk" >>"$out" 2>>"$err"
echo $? >>"$rcf"'

# --- phase 1: clamd ---
split -l 1000 -d -a 5 "$LIST" "$WORK/c."
printf '%s\n' "$WORK"/c.* >"$WORK/queue1"
say "Phase 1: clamdscan with $JOBS parallel workers (Cancel or Ctrl+C stops it)..."
rsudo xargs -r -a "$WORK/queue1" -n 1 -P "$JOBS" \
  bash -c "$WORKER1" worker "$CONF" "$OUT1" "$ERR1" "$RCF1" "$CANCEL" &
SCAN_PID=$!
watch_phase "$SCAN_PID" "$OUT1" "$TOTAL" "Phase 1 (clamd, $JOBS workers)"
{ wait "$SCAN_PID"; } 2>/dev/null
SCAN_PID=""
T_P1=$SECONDS
stop_daemon

# files clamd could not read: "no reply from clamd" or "Can't access file"
if [ "$USER_CANCELLED" -eq 0 ]; then
  sed -n -e 's/: no reply from clamd$//p' -e "s/^ERROR: Can't access file //p" \
    "$OUT1" "$ERR1" | sort -u >"$RETRY"
else
  : >"$RETRY"
fi
RETRY_N="$(wc -l <"$RETRY")"
say "Phase 1 done: $RETRY_N file(s) clamd could not read."

# --- phase 2: clamscan for those files ---
if [ "$RETRY_N" -gt 0 ] && [ "$USER_CANCELLED" -eq 0 ]; then
  J2="$JOBS"
  [ "$J2" -gt "$MAX_BY_MEM" ] && J2="$MAX_BY_MEM"
  [ "$J2" -gt "$RETRY_N" ] && J2="$RETRY_N"
  [ "$J2" -lt 1 ] && J2=1
  split -n "r/$J2" -d -a 3 "$RETRY" "$WORK/r."
  printf '%s\n' "$WORK"/r.* >"$WORK/queue2"
  say "Phase 2: clamscan with $J2 worker(s) on $RETRY_N file(s) (runs as root)..."
  dlg org.kde.kdialog.ProgressDialog.maximum "$RETRY_N"
  rsudo xargs -r -a "$WORK/queue2" -n 1 -P "$J2" \
    bash -c "$WORKER2" worker "$OUT2" "$ERR2" "$RCF2" "$CANCEL" &
  SCAN_PID=$!
  watch_phase "$SCAN_PID" "$OUT2" "$RETRY_N" "Phase 2 (clamscan, $J2 workers)"
  { wait "$SCAN_PID"; } 2>/dev/null
  SCAN_PID=""
fi
T_DONE=$SECONDS
dlg close

# --- merge results ---
cat "$OUT1" "$OUT2" >"$ALL"
SCANNED="$(grep -c -E ': (OK|Empty file|.+ FOUND)$' "$ALL")"
FOUND_LIST="$(grep ' FOUND$' "$ALL")"
FOUND_N="$(grep -c ' FOUND$' "$ALL")"
grep -E ': (OK|Empty file|.+ FOUND)$' "$OUT2" | sed -E 's/: (OK|Empty file|.+ FOUND)$//' | sort -u >"$DONE"
sort -u "$RETRY" | comm -23 - "$DONE" >"$REMAIN"
REMAIN_N="$(wc -l <"$REMAIN")"
NOT_SCANNED=$(( TOTAL - SCANNED ))

# --- log: irregular lines only ---
{
  echo "ClamAV combined scan log - $(date '+%Y-%m-%d %H:%M:%S')"
  echo "Database: $(clamscan --version 2>/dev/null | head -n 1)"
  echo "Signature update: $([ "$FRESH_RC" -eq 0 ] && echo OK || echo "FAILED or skipped (exit $FRESH_RC)")"
  echo "Files in list: $TOTAL | Scanned: $SCANNED | Not scanned: $NOT_SCANNED | Detections: $FOUND_N"
  echo "clamd could not read: $RETRY_N -> retried with clamscan | still unreadable: $REMAIN_N"
  echo "Timing: signature update $((T_UPDATED-T_START))s | daemon start $((T_DAEMON-T_UPDATED))s | file list $((T_LISTED-T_DAEMON))s | clamd $((T_P1-T_LISTED))s | clamscan $((T_DONE-T_P1))s"
  [ "$USER_CANCELLED" -eq 1 ] && echo "NOTE: scan was cancelled before it finished"
  echo
  if [ -n "$FOUND_LIST" ]; then echo "--- detections ---"; echo "$FOUND_LIST"; echo; fi
  if [ -s "$REMAIN" ]; then echo "--- not scanned by either engine ---"; cat "$REMAIN"; echo; fi
  if [ -s "$ERR2" ]; then echo "--- clamscan stderr ---"; cat "$ERR2"; fi
} > "$LOG"

# --- result ---
if [ "$USER_CANCELLED" -eq 1 ]; then
  STATUS="Scan cancelled"; COL="$YEL"
elif [ -n "$FOUND_LIST" ]; then
  STATUS="THREATS FOUND: $FOUND_N"; COL="$RED"
elif [ "$NOT_SCANNED" -gt 0 ]; then
  STATUS="Finished, but $NOT_SCANNED file(s) were not scanned - NOT a clean result"; COL="$YEL"
else
  STATUS="Scan complete - no threats found"; COL="$GRN"
fi

echo
printf '%s%s%s\n' "$COL" "$STATUS" "$RST"
echo "Files scanned     : $SCANNED of $TOTAL"
echo "clamd -> clamscan : $RETRY_N retried, $REMAIN_N still unreadable"
echo "Timing            : clamd $((T_P1-T_LISTED))s, clamscan $((T_DONE-T_P1))s"
echo "Log               : $LOG"
[ "$NOT_SCANNED" -gt 0 ] && [ "$USER_CANCELLED" -eq 0 ] && echo "WARNING: $NOT_SCANNED file(s) not scanned - see log"
[ -n "$FOUND_LIST" ] && { echo; echo "Detections:"; echo "$FOUND_LIST"; }

if [ "$USER_CANCELLED" -eq 1 ]; then
  kdialog --title "$TITLE" --msgbox "Scan cancelled.\nFiles scanned before cancel: $SCANNED of $TOTAL"
elif [ -n "$FOUND_LIST" ]; then
  kdialog --title "$TITLE" --detailedsorry \
    "THREATS FOUND: $FOUND_N\nFiles scanned: $SCANNED of $TOTAL$([ "$NOT_SCANNED" -gt 0 ] && echo "\n$NOT_SCANNED file(s) NOT scanned - not a clean result")\n\nLog: $LOG" \
    "$FOUND_LIST"
elif [ "$NOT_SCANNED" -gt 0 ]; then
  kdialog --title "$TITLE" --detailederror \
    "$NOT_SCANNED file(s) could not be scanned. This is NOT a clean result.\nFiles scanned: $SCANNED of $TOTAL\n\nLog: $LOG" \
    "$(head -n 30 "$REMAIN")"
else
  kdialog --title "$TITLE" --msgbox "Scan complete. No threats found.\nFiles scanned: $SCANNED of $TOTAL\nLog: $LOG"
fi
