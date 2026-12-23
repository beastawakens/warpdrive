#!/bin/sh
# Installs warpdrive to ~/.local/bin and the WarpDrive menu bar app to ~/Applications, and loads its launchd agent.
# --uninstall reverses it. It also removes the old lidwatch agent and binary.
# WARPDRIVE_NO_RELOAD=1 (set by warpdrive update) installs the files only and leaves launchd alone:
# the app that started the update may be running us. The app restarts itself after its own update;
# warpdrive update restarts it after one run from a terminal.
# On Linux it installs the CLI, then linux/install.sh or, inside WSL, windows/install.sh installs the lid watcher.
# --no-build installs an app that app/build.sh already built (warpdrive update builds before it takes its lock).
set -e
here="$(cd "$(dirname "$0")" && pwd)"
bin="$HOME/.local/bin"
mod="$HOME/.local/share/warpdrive/herdr/warpdrive"   # where warpdrive herdr-mod install copies from
appdir="$HOME/Applications"
plist="$HOME/Library/LaunchAgents/dev.warpdrive.app.plist"
old="$HOME/Library/LaunchAgents/dev.warpdrive.lidwatch.plist"
domain="gui/$(id -u)"
reload=yes
[ "${WARPDRIVE_NO_RELOAD:-}" = 1 ] && reload=

if [ "$(uname)" != Darwin ]; then
  part=linux
  case "$(uname -r)" in *[Mm]icrosoft*) part=windows ;; esac
  if [ "${1:-}" = "--uninstall" ]; then
    sh "$here/$part/install.sh" --uninstall
    rm -f "$bin/warpdrive"
    rm -rf "$HOME/.local/share/warpdrive/herdr"
    echo "removed warpdrive and its lid watcher (config and state in ~/.config/warpdrive and ~/.local/state/warpdrive kept)"
    exit 0
  fi
  mkdir -p "$bin" "$mod"
  install -m 755 "$here/warpdrive" "$bin/warpdrive"
  install -m 644 "$here/herdr/warpdrive/main.js" "$here/herdr/warpdrive/mod.json" "$mod/"
  echo "installed warpdrive to $bin"
  [ "${1:-}" = "--no-build" ] && shift
  exec sh "$here/$part/install.sh" "$@"
fi

remove_old() {
  launchctl bootout "$domain" "$old" 2>/dev/null || true   # no-op when not loaded
  rm -f "$old" "$bin/lidwatch"
}

if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "$domain" "$plist" 2>/dev/null || true
  remove_old
  rm -rf "$appdir/WarpDrive.app"
  rm -f "$plist" "$bin/warpdrive"
  rm -rf "$HOME/.local/share/warpdrive/herdr"
  echo "removed warpdrive, WarpDrive.app and the launchd agents (config and state in ~/.config/warpdrive and ~/.local/state/warpdrive kept)"
  exit 0
fi

# Build first, so a failed build changes nothing: not the CLI, not the running app.
if [ "${1:-}" = "--no-build" ]; then
  [ -d "$here/build/WarpDrive.app" ] || { echo "--no-build: $here/build/WarpDrive.app is missing, so nothing was installed" >&2; exit 1; }
elif ! "$here/app/build.sh"; then
  echo "WarpDrive.app did not build (needs swiftc: xcode-select --install), so nothing was installed" >&2
  exit 1
fi
mkdir -p "$bin" "$appdir" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
install -m 755 "$here/warpdrive" "$bin/warpdrive"
mkdir -p "$mod"
install -m 644 "$here/herdr/warpdrive/main.js" "$here/herdr/warpdrive/mod.json" "$mod/"
# Swap the bundle in with two renames, so there is never a moment with no app at that path.
rm -rf "$appdir/WarpDrive.app.new" "$appdir/WarpDrive.app.old"
cp -R "$here/build/WarpDrive.app" "$appdir/WarpDrive.app.new"
[ -e "$appdir/WarpDrive.app" ] && mv "$appdir/WarpDrive.app" "$appdir/WarpDrive.app.old"
mv "$appdir/WarpDrive.app.new" "$appdir/WarpDrive.app"
rm -rf "$appdir/WarpDrive.app.old"
sed "s|@HOME@|$HOME|g" "$here/launchd/dev.warpdrive.app.plist.template" > "$plist"
if [ -z "$reload" ]; then
  echo "installed to $bin and $appdir; launchd left alone (WARPDRIVE_NO_RELOAD=1)"
  exit 0
fi
launchctl bootout "$domain" "$plist" 2>/dev/null || true
remove_old
launchctl bootstrap "$domain" "$plist"
echo "installed to $bin and $appdir; WarpDrive loaded (log: ~/Library/Logs/warpdrive.log)"
