#!/bin/sh
# The Windows lid helper runs this in WSL: warpdrive, with the PATH and ssh agent the user's login shell sets up.
# windows/install.sh copies it to ~/.local/share/warpdrive/windows.
PATH="$HOME/.local/bin:$PATH"
shell=$(getent passwd "$(id -u)" | cut -d: -f7)
case "$shell" in
  */bash | */zsh | */dash | */sh) exec "$shell" -lc 'PATH="$HOME/.local/bin:$PATH" exec warpdrive "$@"' warpdrive "$@" ;;
esac
exec warpdrive "$@"
