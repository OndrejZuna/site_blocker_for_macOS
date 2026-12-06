#!/bin/sh
# Pause Site Blocker: stop it and lift every block. Lasts until you run
# `sudo sh install.sh` again, or until the next restart of the Mac.
#
#   sudo sh pause.sh
set -eu

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo sh $0" >&2; exit 1; }

launchctl bootout system/com.siteblocker 2>/dev/null || true
[ -n "${SUDO_UID:-}" ] && launchctl bootout "gui/$SUDO_UID/com.siteblocker.tabguard" 2>/dev/null || true

sed -i '' '/# --- SITE-BLOCKER START ---/,/# --- SITE-BLOCKER END ---/d' /etc/hosts
for f in /etc/resolver/*; do
    if [ -f "$f" ] && head -n 1 "$f" | grep -q "SITE-BLOCKER managed"; then
        rm -f "$f"
    fi
done
dscacheutil -flushcache
killall -HUP mDNSResponder 2>/dev/null || true

echo "Site Blocker PAUSED — everything is reachable."
echo "Resume with: sudo sh $(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/install.sh"
