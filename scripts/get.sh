#!/bin/sh
# Installs a warpdrive release: downloads the tarball and SHA256SUMS, checks the hash,
# unpacks to ~/.local/share/warpdrive/X.Y.Z and runs its install.sh.
# WARPDRIVE_VERSION=X.Y.Z pins a version. WARPDRIVE_RELEASES_URL is for tests only.
set -eu

base="${WARPDRIVE_RELEASES_URL:-https://github.com/beastawakens/warpdrive/releases}"
version="${WARPDRIVE_VERSION:-}"

die() { echo "warpdrive: $*" >&2; exit 1; }
command -v curl >/dev/null 2>&1 || die "curl is required"
if command -v shasum >/dev/null 2>&1; then sha256="shasum -a 256"
elif command -v sha256sum >/dev/null 2>&1; then sha256=sha256sum   # Linux without Perl
else die "shasum or sha256sum is required"; fi

if [ -z "$version" ]; then
  # /releases/latest redirects to /releases/tag/vX.Y.Z; no API token needed.
  final=$(curl -fsSL -o /dev/null -w '%{url_effective}' "$base/latest") || die "could not find the latest release"
  version=${final##*/v}
fi
echo "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || die "not a version number: $version"

name="warpdrive-$version.tar.gz"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT INT TERM

echo "downloading warpdrive $version"
curl -fsSL -o "$tmp/$name" "$base/download/v$version/$name" || die "could not download $name"
curl -fsSL -o "$tmp/SHA256SUMS" "$base/download/v$version/SHA256SUMS" || die "could not download SHA256SUMS"

# Check only the line for our tarball, so a longer SHA256SUMS does not matter.
grep -F "  $name" "$tmp/SHA256SUMS" > "$tmp/sum" || die "SHA256SUMS has no entry for $name"
(cd "$tmp" && $sha256 -c sum >/dev/null) || die "checksum mismatch for $name; nothing installed"

mkdir "$tmp/x"
tar -xzf "$tmp/$name" -C "$tmp/x"
[ -x "$tmp/x/warpdrive-$version/install.sh" ] || die "$name has no install.sh"

dest="$HOME/.local/share/warpdrive/$version"
mkdir -p "$HOME/.local/share/warpdrive"
rm -rf "$dest"
mv "$tmp/x/warpdrive-$version" "$dest"
"$dest/install.sh"
