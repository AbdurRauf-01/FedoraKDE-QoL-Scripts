#!/usr/bin/env bash
# DNS switcher for Fedora KDE (systemd-resolved, DNS over TLS)
set -uo pipefail

DIR=/etc/systemd/resolved.conf.d
CONF="$DIR/zz-custom-dns.conf"
OLD="$DIR/cloudflare.conf"   # from the manual setup, if present

[[ $EUID -eq 0 ]] || exec sudo bash "$(realpath "$0")" "$@"

systemctl is-active --quiet systemd-resolved || { echo "systemd-resolved is not running."; exit 1; }

# Build "ip#hostname" entries: build HOST IP...
build() {
    local host=$1 ip out=()
    shift
    for ip in "$@"; do out+=("$ip#$host"); done
    echo "${out[*]}"
}

# Control D: controld HOSTPREFIX NUMBER
controld() {
    build "$1.freedns.controld.com" \
        "76.76.2.$2" "76.76.10.$2" "2606:1a40::$2" "2606:1a40:1::$2"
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

    echo "Testing $name..."
    for f in fedoraproject.org kernel.org wikipedia.org; do
        if timeout 10 resolvectl query --cache=no "$f" >/dev/null 2>&1; then ok=1; break; fi
    done

    if ((ok)); then
        echo "OK: now using $name (DNS over TLS)."
    else
        echo "FAILED: $name did not answer. Restoring previous settings."
        rm -f "$CONF"
        cp -p "$backup"/*.conf "$DIR"/ 2>/dev/null
        systemctl restart systemd-resolved
    fi
    rm -rf "$backup"
}

reset_dns() {
    rm -f "$CONF" "$OLD"
    systemctl restart systemd-resolved
    echo "Restored the default DNS (from your router/ISP)."
}

controld_menu() {
    local names=(
        "Hagezi Ultimate" "Hagezi Pro Plus" "Hagezi Pro" "Hagezi Normal"
        "Hagezi Light" "Hagezi TIF (threats only)" "AdGuard Filter"
        "StevenBlack Unified" "1Hosts Lite" "1Hosts Xtra" "OISD Full" "OISD Basic")
    local ids=(
        "x-hagezi-ultimate 45" "x-hagezi-proplus 42" "x-hagezi-pro 41" "x-hagezi-normal 40"
        "x-hagezi-light 37" "x-hagezi-tif 46" "x-adguard 44"
        "x-stevenblack 35" "x-1hosts-lite 38" "x-1hosts-xtra 48" "x-oisd 32" "x-oisd-basic 33")
    local i c

    echo
    echo "--- Control D filters ---"
    for i in "${!names[@]}"; do printf '%2d) %s\n' $((i + 1)) "${names[i]}"; done
    echo " 0) Back"
    read -rp "Choose: " c || exit 0
    [[ $c == 0 ]] && return
    if [[ $c =~ ^[1-9][0-9]?$ ]] && ((c <= ${#names[@]})); then
        # shellcheck disable=SC2086
        apply "Control D: ${names[c-1]}" "$(controld ${ids[c-1]})"
    else
        echo "Invalid choice."
    fi
}

while true; do
    echo
    echo "=== DNS Switcher ==="
    echo "1) Cloudflare"
    echo "2) Quad9"
    echo "3) Control D  >"
    echo "4) Show current DNS"
    echo "5) Restore default DNS"
    echo "0) Exit"
    read -rp "Choose: " choice || exit 0
    case $choice in
        1) apply "Cloudflare" "$(build cloudflare-dns.com 1.1.1.1 1.0.0.1 2606:4700:4700::1111 2606:4700:4700::1001)" ;;
        2) apply "Quad9" "$(build dns.quad9.net 9.9.9.9 149.112.112.112 2620:fe::fe 2620:fe::9)" ;;
        3) controld_menu ;;
        4) resolvectl status ;;
        5) reset_dns ;;
        0) exit 0 ;;
        *) echo "Invalid choice." ;;
    esac
done
