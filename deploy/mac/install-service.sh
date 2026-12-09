#!/bin/bash
# Run CHADCLIP's backend as a macOS login service: starts at login, restarts after a crash, one instance only.
# Usage: bash deploy/mac/install-service.sh [install|uninstall|status]
set -euo pipefail
LABEL="com.stevenvictor.chadclip.backend"
REPO="${CHADCLIP_HOME:-$HOME/Documents/CHADCLIP}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOGS="$HOME/Library/Logs/CHADCLIP"
DOMAIN="gui/$(id -u)"
case "${1:-install}" in
  install)
    mkdir -p "$LOGS" "$HOME/Library/LaunchAgents"
    cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$REPO/.venv/bin/python</string><string>-m</string><string>hq</string><string>serve</string></array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$REPO/data/chad-practice-tools:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOGS/backend.log</string>
  <key>StandardErrorPath</key><string>$LOGS/backend.err.log</string>
</dict></plist>
PL
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    launchctl kickstart -k "$DOMAIN/$LABEL"
    echo "installed $LABEL (logs: $LOGS)";;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"; echo "removed $LABEL";;
  status)
    launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -E "state|pid|last exit" || echo "not loaded"
    curl -s -m 3 -o /dev/null -w "api: %{http_code}\n" http://127.0.0.1:8000/api/desk/board || true;;
esac
