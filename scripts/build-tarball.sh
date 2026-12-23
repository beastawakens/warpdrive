#!/bin/sh
# Builds dist/warpdrive-X.Y.Z.tar.gz and dist/SHA256SUMS from the checkout. X.Y.Z comes from VERSION in warpdrive.
set -eu
cd "$(dirname "$0")/.."
version=$(python3 warpdrive --version)
[ -n "$version" ] || { echo "no VERSION in warpdrive" >&2; exit 1; }
top="warpdrive-$version"
rm -rf dist
mkdir -p "dist/$top"
cp -R warpdrive app launchd linux windows install.sh LICENSE.md README.md CHANGELOG.md "dist/$top/"
# The mod's two files only: herdr-app check leaves type files beside them.
mkdir -p "dist/$top/herdr/warpdrive"
cp herdr/warpdrive/main.js herdr/warpdrive/mod.json "dist/$top/herdr/warpdrive/"
rm -rf "dist/$top/linux/__pycache__"   # the tests leave it
# COPYFILE_DISABLE: macOS tar would add ._ files for extended attributes, which warpdrive update refuses.
# --no-xattrs: without it, tar on Linux warns about each file as the curl installer unpacks it.
(cd dist && COPYFILE_DISABLE=1 tar --no-xattrs -czf "$top.tar.gz" "$top" && rm -rf "$top" && shasum -a 256 "$top.tar.gz" > SHA256SUMS)
echo "built dist/$top.tar.gz"
