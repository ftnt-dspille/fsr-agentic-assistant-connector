#!/usr/bin/env bash
# Install (or remove) the launchd job that runs the soak tick every 5 minutes.
# usage: soak_launchd.sh <repo> <python> <state file> install|uninstall
set -euo pipefail
repo="$1"; py="$2"; state="$3"; verb="${4:-install}"
label="com.fsr.soak-tick"
plist="$HOME/Library/LaunchAgents/$label.plist"
log_dir="$(dirname "$state")"
if [ "$verb" = "uninstall" ]; then
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  rm -f "$plist"; echo "soak: launchd job removed"; exit 0
fi
mkdir -p "$log_dir" "$HOME/Library/LaunchAgents"
cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>
    <string>$py</string><string>$repo/scripts/soak.py</string><string>tick</string>
    <string>--state</string><string>$state</string>
  </array>
  <key>WorkingDirectory</key><string>$repo</string>
  <key>EnvironmentVariables</key><dict>
    <key>FSRPB_DEV</key><string>1</string>
    <key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>
  </dict>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$log_dir/tick.log</string>
  <key>StandardErrorPath</key><string>$log_dir/tick.log</string>
</dict></plist>
PLIST
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "soak: launchd job $label installed (every 5 min, log $log_dir/tick.log)"
