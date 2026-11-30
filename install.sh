#!/bin/sh
# Installs warpdrive to ~/.local/bin and the WarpDrive menu bar app to ~/Applications, and loads its launchd agent.
# --uninstall reverses it. It also removes the old lidwatch agent and binary.
set -e
here="$(cd "$(dirname "$0")" && pwd)"
bin="$HOME/.local/bin"
appdir="$HOME/Applications"
plist="$HOME/Library/LaunchAgents/dev.warpdrive.app.plist"
old="$HOME/Library/LaunchAgents/dev.warpdrive.lidwatch.plist"
domain="gui/$(id -u)"

remove_old() {
  launchctl bootout "$domain" "$old" 2>/dev/null || true   # no-op when not loaded
  rm -f "$old" "$bin/lidwatch"
}

if [ "$1" = "--uninstall" ]; then
  launchctl bootout "$domain" "$plist" 2>/dev/null || true
  remove_old
  rm -rf "$appdir/WarpDrive.app"
  rm -f "$plist" "$bin/warpdrive"
  echo "removed warpdrive, WarpDrive.app and the launchd agents (config and state in ~/.config/warpdrive and ~/.local/state/warpdrive kept)"
  exit 0
fi

mkdir -p "$bin" "$appdir"
install -m 755 "$here/warpdrive" "$bin/warpdrive"
# Build before touching the running app, so a failed build leaves it as it was.
if ! "$here/app/build.sh"; then
  echo "installed warpdrive to $bin; WarpDrive.app did not build (needs swiftc: xcode-select --install), so the running one, if any, was left alone" >&2
  exit 1
fi
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
launchctl bootout "$domain" "$plist" 2>/dev/null || true
remove_old
rm -rf "$appdir/WarpDrive.app"
cp -R "$here/build/WarpDrive.app" "$appdir/WarpDrive.app"
sed "s|@HOME@|$HOME|g" "$here/launchd/dev.warpdrive.app.plist.template" > "$plist"
launchctl bootstrap "$domain" "$plist"
echo "installed to $bin and $appdir; WarpDrive loaded (log: ~/Library/Logs/warpdrive.log)"
