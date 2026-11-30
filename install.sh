#!/bin/sh
# Installs warpdrive and lidwatch to ~/.local/bin and loads the launchd agent. --uninstall reverses it.
set -e
here="$(cd "$(dirname "$0")" && pwd)"
bin="$HOME/.local/bin"
plist="$HOME/Library/LaunchAgents/dev.warpdrive.lidwatch.plist"
domain="gui/$(id -u)"

if [ "$1" = "--uninstall" ]; then
  launchctl bootout "$domain" "$plist" 2>/dev/null || true   # no-op when not loaded
  rm -f "$plist" "$bin/lidwatch" "$bin/warpdrive"
  echo "removed warpdrive, lidwatch and the launchd agent (config and state in ~/.config/warpdrive and ~/.local/state/warpdrive kept)"
  exit 0
fi

mkdir -p "$bin"
install -m 755 "$here/warpdrive" "$bin/warpdrive"
# Build before touching the running lidwatch, so a failed build leaves it as it was.
if ! "$here/lidwatch/build.sh"; then
  echo "installed warpdrive to $bin; lidwatch did not build (needs swiftc: xcode-select --install), so the running one, if any, was left alone" >&2
  exit 1
fi
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
launchctl bootout "$domain" "$plist" 2>/dev/null || true   # no-op when not loaded
install -m 755 "$here/lidwatch/lidwatch" "$bin/lidwatch"
sed "s|@HOME@|$HOME|g" "$here/launchd/dev.warpdrive.lidwatch.plist.template" > "$plist"
launchctl bootstrap "$domain" "$plist"
echo "installed to $bin; lidwatch loaded (log: ~/Library/Logs/warpdrive-lidwatch.log)"
