#!/bin/sh
# Builds dist/warpdrive-X.Y.Z.tar.gz and dist/SHA256SUMS from the checkout. X.Y.Z comes from VERSION in warpdrive.
set -eu
cd "$(dirname "$0")/.."
version=$(sed -nE "s/^VERSION = ['\"]([^'\"]+)['\"].*/\1/p" warpdrive)
[ -n "$version" ] || { echo "no VERSION in warpdrive" >&2; exit 1; }
top="warpdrive-$version"
rm -rf dist
mkdir -p "dist/$top"
cp -R warpdrive app launchd install.sh LICENSE.md README.md CHANGELOG.md "dist/$top/"
# COPYFILE_DISABLE: macOS tar would add ._ files for extended attributes, which warpdrive update refuses.
(cd dist && COPYFILE_DISABLE=1 tar -czf "$top.tar.gz" "$top" && rm -rf "$top" && shasum -a 256 "$top.tar.gz" > SHA256SUMS)
echo "built dist/$top.tar.gz"
