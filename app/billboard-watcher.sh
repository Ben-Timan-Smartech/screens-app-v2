#!/bin/bash
# Billboard watcher, for the Mac that runs SEDNA.
#
# Installs a LaunchAgent that checks in with the Screens CMS every minute:
# is SEDNA running, the displays, free disk, the Mac's clock. Every 5 minutes
# it also sends a screenshot, so the CMS shows what is on the board.
#
# The CMS fills in its address and this Mac's key when it serves the script.
#   install:   curl -fsSL "<link from the CMS>" | bash
#   uninstall: curl -fsSL "<link from the CMS>" | bash -s uninstall
# No admin password needed: it all lives in this user's Library folder.

set -u
SERVER="__SERVER__"
KEY="__KEY__"
VERSION="__VERSION__"
LABEL="com.smartech.billboard-watcher"
DIR="$HOME/Library/Application Support/Smartech Billboard Watcher"
AGENT="$HOME/Library/LaunchAgents/$LABEL.plist"
GUI="gui/$(id -u)"

stop_agent() {
  launchctl bootout "$GUI/$LABEL" >/dev/null 2>&1 || launchctl unload "$AGENT" >/dev/null 2>&1 || true
}

if [ "${1:-}" = "uninstall" ]; then
  stop_agent
  rm -f "$AGENT"
  rm -rf "$DIR"
  echo "Billboard watcher removed."
  exit 0
fi

if [ "$(uname)" != "Darwin" ]; then
  echo "This is for the Mac that runs SEDNA."
  exit 1
fi

mkdir -p "$DIR/state" "$HOME/Library/LaunchAgents"

# -- The check itself (runs every minute) ------------------------------
cat > "$DIR/watch.sh" <<'WATCH'
#!/bin/bash
SERVER="__SERVER__"
KEY="__KEY__"
VERSION="__VERSION__"
DIR="$HOME/Library/Application Support/Smartech Billboard Watcher"
STATE="$DIR/state"
LOG="$DIR/watch.log"
mkdir -p "$STATE"
# Keep the log small.
if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 1000000 ]; then : > "$LOG"; fi

# Plain characters only, so nothing can break the JSON.
clean() { printf '%s' "$1" | tr -cd 'A-Za-z0-9 ._:()+,/-' | cut -c1-"${2:-100}"; }

now=$(date +%s)
minute=$(( now / 60 ))
host=$(clean "$(scutil --get ComputerName 2>/dev/null || hostname)")
macos=$(clean "$(sw_vers -productVersion 2>/dev/null)" 40)
model=$(clean "$(sysctl -n hw.model 2>/dev/null)" 60)
boot=$(sysctl -n kern.boottime 2>/dev/null | awk -F'[ ,]+' '{print $4}')
uptime_s=null
case "$boot" in ''|*[!0-9]*) ;; *) uptime_s=$(( now - boot )) ;; esac
disk_free=$(df -k / | awk 'NR==2 {printf "%.1f", $4/1048576}')
disk_total=$(df -k / | awk 'NR==2 {printf "%.1f", $2/1048576}')

# SEDNA processes, by app name.
sedna=""
while IFS= read -r path; do
  [ -z "$path" ] && continue
  name=$(clean "$(basename "$path")" 80)
  [ -n "$name" ] && sedna="$sedna${sedna:+,}$(printf '"%s"' "$name")"
done <<PROCS
$(ps -axo comm= | grep -i sedna | grep -v grep | sort -u)
PROCS

# Displays: system_profiler is slow, so every 5 minutes, cached between.
if [ $(( minute % 5 )) -eq 0 ] || [ ! -f "$STATE/displays" ]; then
  system_profiler SPDisplaysDataType 2>/dev/null | awk '
    /Displays:/ { inside = 1; next }
    inside && /^        [^ ][^:]*:$/ { name = $0; sub(/^ +/, "", name); sub(/:$/, "", name) }
    inside && /Resolution:/ { res = $0; sub(/.*Resolution: */, "", res); print name "|" res }
  ' > "$STATE/displays.new" && mv "$STATE/displays.new" "$STATE/displays"
fi
displays=""
if [ -f "$STATE/displays" ]; then
  while IFS='|' read -r dname dres; do
    [ -z "$dname$dres" ] && continue
    displays="$displays${displays:+,}$(printf '{"name":"%s","res":"%s"}' "$(clean "$dname" 80)" "$(clean "$dres" 40)")"
  done < "$STATE/displays"
fi

# Screenshot of the main display every 5 minutes (and on the first run).
shot_error=""
if [ $(( minute % 5 )) -eq 0 ] || [ ! -f "$STATE/shot-sent" ]; then
  png="$STATE/shot.png"; jpg="$STATE/shot.jpg"
  rm -f "$png" "$jpg"
  if screencapture -x -t png "$png" >/dev/null 2>&1 && [ -s "$png" ]; then
    sips -s format jpeg -s formatOptions 60 -Z 1600 "$png" --out "$jpg" >/dev/null 2>&1
    if [ -s "$jpg" ]; then
      code=$(curl -s -o /dev/null -w '%{http_code}' -m 30 -X POST \
        -H "Content-Type: image/jpeg" --data-binary @"$jpg" \
        "$SERVER/api/billboard/watcher/$KEY/shot")
      if [ "$code" = "200" ]; then touch "$STATE/shot-sent"; else shot_error="screenshot upload got HTTP $code"; fi
    else
      shot_error="could not shrink the screenshot"
    fi
  else
    shot_error="screencapture failed"
  fi
  rm -f "$png" "$jpg"
fi

json=$(printf '{"version":"%s","host":"%s","macos":"%s","model":"%s","uptimeS":%s,"clock":%s,"diskFreeGB":%s,"diskTotalGB":%s,"sedna":[%s],"displays":[%s],"displaysChecked":true,"shotError":"%s"}' \
  "$VERSION" "$host" "$macos" "$model" "$uptime_s" "$now" "${disk_free:-null}" "${disk_total:-null}" "$sedna" "$displays" "$(clean "$shot_error" 200)")
code=$(curl -s -o /dev/null -w '%{http_code}' -m 20 -X POST \
  -H "Content-Type: application/json" --data-binary "$json" \
  "$SERVER/api/billboard/watcher/$KEY/report")
echo "$(date '+%Y-%m-%d %H:%M:%S') report HTTP $code${shot_error:+ ($shot_error)}" >> "$LOG"
[ "$code" = "200" ]
WATCH
chmod 755 "$DIR/watch.sh"

# -- Run it every minute, and after every restart or log-in -----------
cat > "$AGENT" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$DIR/watch.sh</string></array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
</dict>
</plist>
PLIST

stop_agent
launchctl bootstrap "$GUI" "$AGENT" >/dev/null 2>&1 || launchctl load -w "$AGENT"

sleep 3
if tail -n 1 "$DIR/watch.log" 2>/dev/null | grep -q "HTTP 200"; then
  echo "Billboard watcher installed. The CMS Billboard page shows this Mac now."
else
  echo "Installed, but the first check-in didn't reach the CMS yet:"
  tail -n 3 "$DIR/watch.log" 2>/dev/null
  echo "It tries again every minute."
fi
echo "If the CMS screenshot shows only the desktop background, allow /bin/bash under"
echo "System Settings > Privacy & Security > Screen Recording."
