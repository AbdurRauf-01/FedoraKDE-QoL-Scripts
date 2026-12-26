#!/usr/bin/env bash
# DNS switcher for Fedora KDE (systemd-resolved, DNS over TLS).
# Double-click: GUI dialogs (kdialog, or zenity as fallback).
# Terminal:     ./dns-switcher.sh

set -uo pipefail
SELF="$(readlink -f "$0")"
TITLE="DNS Switcher"

DIR=/etc/systemd/resolved.conf.d
CONF="$DIR/zz-custom-dns.conf"
OLD="$DIR/cloudflare.conf"   # from the manual setup, if present

# key|label
CONTROLD=(
    "x-hagezi-ultimate|Hagezi Ultimate"
    "x-hagezi-proplus|Hagezi Pro Plus"
    "x-hagezi-pro|Hagezi Pro"
    "x-hagezi-normal|Hagezi Normal"
    "x-hagezi-light|Hagezi Light"
    "x-hagezi-tif|Hagezi TIF (threats only)"
    "x-adguard|AdGuard Filter"
    "x-stevenblack|StevenBlack Unified"
    "x-1hosts-lite|1Hosts Lite"
    "x-1hosts-xtra|1Hosts Xtra"
    "x-oisd|OISD Full"
    "x-oisd-basic|OISD Basic"
)

# ---------- privileged part (runs as root) ----------
# Build "ip#hostname" entries: build HOST IP...
build() {
    local host=$1 ip out=()
    shift
    for ip in "$@"; do out+=("$ip#$host"); done
    echo "${out[*]}"
}

controld() {
    local host="$1.freedns.controld.com" ips
    ips=$(timeout 10 getent ahosts "$host" | awk '{print $1}' | sort -u)
    # Fallback: documented Secure DNS endpoints of freedns.controld.com
    [[ -n $ips ]] || ips="76.76.2.11 76.76.10.11 2606:1a40::11 2606:1a40:1::11"
    # shellcheck disable=SC2086
    build "$host" $ips
}

apply() {
    local name=$1 servers=$2 backup f ok=0
    backup=$(mktemp -d)
    for f in "$CONF" "$OLD"; do [[ -f $f ]] && cp -p "$f" "$backup/"; done

    mkdir -p "$DIR"
    rm -f "$OLD"
    # The empty DNS= clears servers set by earlier config files
    printf '[Resolve]\nDNS=\nDNS=%s\nDNSOverTLS=yes\nDomains=~.\n' "$servers" > "$CONF"
    chmod 644 "$CONF"

    systemctl restart systemd-resolved
    sleep 2
    resolvectl flush-caches

    for f in fedoraproject.org kernel.org wikipedia.org; do
        if timeout 10 resolvectl query --cache=no "$f" >/dev/null 2>&1; then ok=1; break; fi
    done

    if ((ok)); then
        rm -rf "$backup"
        echo "OK: now using $name (DNS over TLS)."
        return 0
    fi

    rm -f "$CONF"
    cp -p "$backup"/*.conf "$DIR"/ 2>/dev/null
    systemctl restart systemd-resolved
    rm -rf "$backup"
    echo "FAILED: $name did not answer. Previous settings restored."
    local ip=${servers%%#*}
    if timeout 5 bash -c "exec 3<>/dev/tcp/$ip/853" 2>/dev/null; then
        echo "Port 853 on $ip is reachable. Details: journalctl -u systemd-resolved -n 30"
    else
        echo "Port 853 on $ip is not reachable (network or ISP may block it)."
    fi
    return 1
}

if [[ $EUID -eq 0 && -n ${1:-} ]]; then
    systemctl is-active --quiet systemd-resolved || { echo "systemd-resolved is not running."; exit 1; }
    case $1 in
        cloudflare)
            apply "Cloudflare" "$(build cloudflare-dns.com 1.1.1.1 1.0.0.1 2606:4700:4700::1111 2606:4700:4700::1001)" ;;
        quad9)
            apply "Quad9" "$(build dns.quad9.net 9.9.9.9 149.112.112.112 2620:fe::fe 2620:fe::9)" ;;
        reset)
            rm -f "$CONF" "$OLD"
            systemctl restart systemd-resolved
            echo "Restored the default DNS (from your router/ISP)." ;;
        *)
            for entry in "${CONTROLD[@]}"; do
                if [[ ${entry%%|*} == "$1" ]]; then
                    apply "Control D: ${entry#*|}" "$(controld "$1")"
                    exit
                fi
            done
            echo "Unknown option: $1"; exit 1 ;;
    esac
    exit
fi

# ---------- user part (dialogs) ----------
[[ -t 0 ]] && TERMINAL_MODE=1 || TERMINAL_MODE=""

if [[ -z $TERMINAL_MODE ]] && ! command -v kdialog >/dev/null 2>&1 && ! command -v zenity >/dev/null 2>&1; then
    echo "No dialog tool found (install kdialog or zenity)." >&2
    exit 1
fi

show() {  # $1 = text, $2 = info|error
    if [[ -n $TERMINAL_MODE ]]; then
        echo "$1"
    elif command -v kdialog >/dev/null 2>&1; then
        if [[ $2 == error ]]; then kdialog --title "$TITLE" --error "$1"
        else kdialog --title "$TITLE" --msgbox "$1"; fi
    else
        zenity --"$2" --title "$TITLE" --text "$1"
    fi
}

menu() {  # $1 = prompt, then key label pairs; prints the chosen key
    local prompt=$1
    shift
    if [[ -n $TERMINAL_MODE ]]; then
        local keys=() i=0 c
        echo >&2
        echo "$prompt" >&2
        while (($#)); do
            keys+=("$1"); i=$((i + 1))
            printf '%2d) %s\n' "$i" "$2" >&2
            shift 2
        done
        echo " 0) Back / Exit" >&2
        read -rp "Choose: " c || return 1
        [[ $c == 0 ]] && return 1
        if [[ $c =~ ^[1-9][0-9]?$ ]] && ((c <= i)); then echo "${keys[c-1]}"; else echo invalid; fi
    elif command -v kdialog >/dev/null 2>&1; then
        kdialog --title "$TITLE" --menu "$prompt" "$@"
    else
        zenity --list --title "$TITLE" --text "$prompt" --height 450 \
            --column Key --column Option --hide-column 1 --print-column 1 "$@"
    fi
}

status() {
    local tmp
    if [[ -n $TERMINAL_MODE ]]; then resolvectl status; return; fi
    tmp=$(mktemp)
    resolvectl status > "$tmp" 2>&1
    if command -v kdialog >/dev/null 2>&1; then
        kdialog --title "$TITLE" --textbox "$tmp" 800 500
    else
        zenity --text-info --title "$TITLE" --filename "$tmp" --width 800 --height 500
    fi
    rm -f "$tmp"
}

run_root() {  # $1 = key
    local out rc
    if [[ $EUID -eq 0 ]]; then
        out=$(bash "$SELF" "$1" 2>&1); rc=$?
    elif [[ -n $TERMINAL_MODE ]]; then
        out=$(sudo bash "$SELF" "$1"); rc=$?
    else
        out=$(pkexec bash "$SELF" "$1" 2>&1); rc=$?
    fi
    if [[ $rc -eq 0 ]]; then
        show "$out" info
    elif [[ $rc -eq 126 || $rc -eq 127 ]]; then
        show "Authentication cancelled or failed. Nothing was changed." error
    else
        show "${out:-Something went wrong.}" error
    fi
}

while true; do
    choice=$(menu "Choose a DNS option:" \
        cloudflare "Cloudflare" \
        quad9 "Quad9" \
        controld "Control D  >" \
        status "Show current DNS" \
        reset "Restore default DNS") || exit 0

    case $choice in
        controld)
            args=()
            for entry in "${CONTROLD[@]}"; do args+=("${entry%%|*}" "${entry#*|}"); done
            sub=$(menu "Control D filters:" "${args[@]}") || continue
            [[ $sub == invalid ]] && { show "Invalid choice." error; continue; }
            run_root "$sub" ;;
        status) status ;;
        cloudflare|quad9|reset) run_root "$choice" ;;
        *) show "Invalid choice." error ;;
    esac
done
