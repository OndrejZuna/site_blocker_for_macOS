#!/bin/sh
# Install or update Site Blocker and apply config.json. Safe to run again
# any time: after editing config.json, after changing the code, or to resume
# after pause.sh.
#
#   sudo sh install.sh
set -eu

SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
APP_DIR="/Library/Application Support/SiteBlocker"
PY=/usr/bin/python3
BIN=/usr/local/bin/siteblocker
DAEMON_LABEL=com.siteblocker
DAEMON_PLIST=/Library/LaunchDaemons/$DAEMON_LABEL.plist
AGENT_LABEL=com.siteblocker.tabguard

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run with sudo: sudo sh $0"
USER_NAME=${SUDO_USER:-}
[ -n "$USER_NAME" ] && [ "$USER_NAME" != root ] || die "run it from your own account with sudo"
USER_ID=$(id -u "$USER_NAME")
USER_HOME=$(dscl . -read "/Users/$USER_NAME" NFSHomeDirectory | sed 's/^NFSHomeDirectory: //')
[ -d "$USER_HOME" ] || die "cannot find home folder of $USER_NAME"
USER_DATA="$USER_HOME/Library/Application Support/SiteBlocker"
TABS_FILE="$USER_DATA/tabs.json"
AGENT_PLIST="$USER_HOME/Library/LaunchAgents/$AGENT_LABEL.plist"

# 1. Never install a broken config.
"$PY" "$SRC/blocker.py" check "$SRC/config.json" || die "fix config.json first; nothing was changed"

# 2. Stop what is running (the daemon re-applies everything on start).
launchctl bootout "system/$DAEMON_LABEL" 2>/dev/null || true
launchctl bootout "gui/$USER_ID/$AGENT_LABEL" 2>/dev/null || true

# 3. Install root-owned, so the code and today's usage need sudo to change.
say "Installing to $APP_DIR"
mkdir -p "$APP_DIR"
chown root:wheel "$APP_DIR"
chmod 755 "$APP_DIR"
install -o root -g wheel -m 755 "$SRC/blocker.py"  "$APP_DIR/blocker.py"
install -o root -g wheel -m 644 "$SRC/tabguard.py" "$APP_DIR/tabguard.py"
install -o root -g wheel -m 644 "$SRC/config.json" "$APP_DIR/config.json"
mkdir -p /usr/local/bin
ln -sf "$APP_DIR/blocker.py" "$BIN"
sudo -u "$USER_NAME" mkdir -p "$USER_DATA" "$USER_HOME/Library/LaunchAgents"

# 4. One-time migration from the old ~/.site-blocker layout.
OLD="$USER_HOME/.site-blocker"
if [ -d "$OLD" ]; then
    if [ -f "$OLD/state.json" ] && [ ! -f "$APP_DIR/state.json" ]; then
        say "Carrying over today's usage"
        install -o root -g wheel -m 644 "$OLD/state.json" "$APP_DIR/state.json"
    fi
    TRASH="$USER_HOME/.Trash/site-blocker-old-$(date +%Y%m%d-%H%M%S)"
    say "Moving old $OLD to the Trash"
    mkdir -p "$USER_HOME/.Trash"
    mv "$OLD" "$TRASH"
fi
# The old firewall (pf) layer is unused unless pf.conf still loads it.
if ! grep -q siteblocker /etc/pf.conf 2>/dev/null; then
    rm -f /etc/pf.anchors/com.siteblocker /etc/pf.anchors/com.ips
fi

# 5. launchd jobs.
cat > "$DAEMON_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>                <string>$DAEMON_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
        <string>$APP_DIR/blocker.py</string>
        <string>daemon</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>SITEBLOCKER_TABS</key> <string>$TABS_FILE</string>
    </dict>
    <key>RunAtLoad</key>            <true/>
    <key>KeepAlive</key>            <true/>
    <key>ThrottleInterval</key>     <integer>10</integer>
    <key>StandardOutPath</key>      <string>$APP_DIR/daemon.log</string>
    <key>StandardErrorPath</key>    <string>$APP_DIR/daemon.log</string>
</dict>
</plist>
EOF
chown root:wheel "$DAEMON_PLIST"
chmod 644 "$DAEMON_PLIST"

cat > "$AGENT_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>                <string>$AGENT_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
        <string>$APP_DIR/tabguard.py</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>SITEBLOCKER_TABS</key> <string>$TABS_FILE</string>
    </dict>
    <key>RunAtLoad</key>            <true/>
    <key>KeepAlive</key>            <true/>
    <key>ThrottleInterval</key>     <integer>10</integer>
    <key>LimitLoadToSessionType</key> <string>Aqua</string>
    <key>StandardOutPath</key>      <string>$USER_DATA/tabguard.log</string>
    <key>StandardErrorPath</key>    <string>$USER_DATA/tabguard.log</string>
</dict>
</plist>
EOF
chown "$USER_NAME":staff "$AGENT_PLIST"
chmod 644 "$AGENT_PLIST"
plutil -lint "$DAEMON_PLIST" "$AGENT_PLIST" >/dev/null || die "generated plist is invalid"

# 6. Start both. bootstrap can briefly fail right after bootout, so retry.
start() {
    i=0
    until launchctl bootstrap "$1" "$2" 2>/dev/null; do
        i=$((i + 1))
        [ "$i" -lt 5 ] || die "could not start $2"
        sleep 1
    done
}
say "Starting daemon and tab guard"
start system "$DAEMON_PLIST"
start "gui/$USER_ID" "$AGENT_PLIST"

sleep 4
tail -n 3 "$APP_DIR/daemon.log" 2>/dev/null || true
"$PY" "$APP_DIR/blocker.py" status
echo "If macOS asks whether python3 may control Safari / Google Chrome, click Allow."
