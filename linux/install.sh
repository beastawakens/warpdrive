#!/bin/sh
# Installs the lid watcher; install.sh runs it. --uninstall reverses it. WARPDRIVE_NO_RELOAD=1 installs files only.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
share="$HOME/.local/share/warpdrive"
units="$HOME/.config/systemd/user"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"   # a su shell lacks it, and systemctl --user needs it

if [ "${1:-}" = "--uninstall" ]; then
  systemctl --user disable --now warpdrive.service 2>/dev/null || true
  rm -f "$units/warpdrive.service" "$units/default.target.wants/warpdrive.service" "$share/lidwatch.py"
  systemctl --user daemon-reload 2>/dev/null || true
  exit 0
fi

mkdir -p "$share" "$units"
install -m 755 "$here/lidwatch.py" "$share/lidwatch.py"
install -m 644 "$here/warpdrive.service" "$units/warpdrive.service"
if [ "${WARPDRIVE_NO_RELOAD:-}" = 1 ]; then
  echo "installed the lid watcher; the running one is left alone (WARPDRIVE_NO_RELOAD=1)"
  exit 0
fi
if ! systemctl --user daemon-reload 2>/dev/null; then
  echo "no systemd user session here, so nothing watches the lid; warpdrive go and warpdrive back still work"
  exit 0
fi
systemctl --user enable warpdrive.service
systemctl --user restart warpdrive.service
echo "lid watcher running (log: journalctl --user -u warpdrive)"
