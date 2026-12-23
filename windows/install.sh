#!/bin/sh
# Installs the lid helper in Windows, from inside WSL; install.sh runs it. --uninstall reverses it.
# It changes what closing the lid does in Windows, so it asks first; --yes agrees for scripts.
# WARPDRIVE_NO_RELOAD=1 installs files only.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
share="$HOME/.local/share/warpdrive/windows"

die() { echo "$*" >&2; exit 1; }
# A login shell can drop the Windows folders from PATH, so look in the usual place too.
powershell=$(command -v powershell.exe || echo /mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe)
# From /dev/null: this script may itself be coming in on stdin (curl | sh).
helper() {
  script=$(wslpath -w "$here/helper.ps1") &&
    "$powershell" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$script" "$@" </dev/null
}

if [ "${WARPDRIVE_NO_RELOAD:-}" = 1 ] && [ "${1:-}" != --uninstall ]; then
  [ -d "$share" ] || exit 0  # the helper was never installed
  install -m 755 "$here/lid.sh" "$share/lid.sh"
  # warpdrive itself is already new, so a failure here must not stop the rest of warpdrive update.
  helper files || echo "the Windows lid helper was not updated, so the old one stays; run install.sh again" >&2
  exit 0
fi
[ -x "$powershell" ] || die "cannot find powershell.exe, so the lid helper was left alone; is WSL interop on?"

yes=
case "${1:-}" in
  --uninstall)
    helper uninstall || die "the Windows lid helper was not removed, so nothing else was; see above"
    rm -rf "$share"
    exit 0 ;;
  --yes) yes=y ;;
  "") ;;
  *) die "unknown option $1" ;;
esac

[ -n "${WSL_DISTRO_NAME:-}" ] || die "WSL_DISTRO_NAME is not set: run this in a WSL terminal, as yourself"
now=$(helper show | tr -d '\r')
[ -n "$now" ] || die "the lid helper was not installed; see above"
cat <<EOF
When you close the lid now, Windows does this: $now.
To move your sessions first, warpdrive sets this to "do nothing" while its helper runs. The helper then puts the laptop
to sleep (or does what you had chosen) itself, at most 28 seconds after the lid closes.
Your own setting comes back when you uninstall warpdrive or sign out. If the helper crashes, it starts again within
about a minute. If the laptop loses power, the lid does nothing until you next sign in.
This is a preview: nobody has tried it on a real laptop yet.
EOF
if [ -z "$yes" ]; then
  { printf 'Change the lid setting and install the helper? [y/N] ' >/dev/tty && read -r yes </dev/tty; } 2>/dev/null ||
    die "no terminal to ask in, so the lid helper was not installed; to agree, run: ./install.sh --yes"
fi
case "$yes" in y | Y | yes | YES) ;; *) die "the lid helper was not installed; warpdrive itself is" ;; esac
mkdir -p "$share"
install -m 755 "$here/lid.sh" "$share/lid.sh"
helper install "$WSL_DISTRO_NAME" "$(id -un)" "$share/lid.sh"
helper restart
echo 'installed the lid helper in Windows (log: %LOCALAPPDATA%\warpdrive\lid.log)'
