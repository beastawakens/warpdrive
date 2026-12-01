#!/bin/sh
# Points the Homebrew tap at a release: scripts/bump-tap.sh X.Y.Z
# Needs gh logged in (or GH_TOKEN set) with push rights to beastawakens/homebrew-tap. The release must exist.
set -eu
version="${1:-}"
echo "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || { echo "usage: $0 X.Y.Z" >&2; exit 2; }
cd "$(dirname "$0")/.."
src="$PWD/packaging/homebrew/warpdrive.rb"
tap="${WARPDRIVE_TAP_REPO:-beastawakens/homebrew-tap}"
name="warpdrive-$version.tar.gz"
base="https://github.com/beastawakens/warpdrive/releases/download/v$version"
url="$base/$name"
die() { echo "$*" >&2; exit 1; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT INT TERM
# Download to files and check against the release's SHA256SUMS: hashing a failed download would pin the hash of nothing.
curl -fsSL -o "$work/$name" "$url" || die "could not download $url"
curl -fsSL -o "$work/SHA256SUMS" "$base/SHA256SUMS" || die "could not download $base/SHA256SUMS"
grep -F "  $name" "$work/SHA256SUMS" > "$work/sum" || die "SHA256SUMS has no entry for $name"
(cd "$work" && shasum -a 256 -c sum >/dev/null) || die "$name does not match the release's SHA256SUMS"
sha=$(cut -d' ' -f1 "$work/sum")

gh repo clone "$tap" "$work/tap" -- --quiet
mkdir -p "$work/tap/Formula"
sed -E -e '1{/^# Copied to Formula/d;}' -e "s|^  url .*|  url \"$url\"|" -e "s|^  sha256 .*|  sha256 \"$sha\"|" "$src" > "$work/tap/Formula/warpdrive.rb"
cd "$work/tap"
if [ -z "$(git status --porcelain)" ]; then echo "tap already at $version"; exit 0; fi
# A CI runner has no git identity; a person's own one wins.
git config user.name >/dev/null || git config user.name 'github-actions[bot]'
git config user.email >/dev/null || git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
git add Formula/warpdrive.rb
git commit -q -m "warpdrive $version"
# gh as the credential helper for this push only, so GH_TOKEN alone is enough (a clone made by gh does not keep one).
git -c credential.helper= -c 'credential.helper=!gh auth git-credential' push -q
echo "tap now at warpdrive $version"
