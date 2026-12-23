#!/bin/sh
# Builds build/WarpDrive.app from WarpDrive.swift (needs swiftc: xcode-select --install).
set -e
[ "$(uname)" = Darwin ] || exit 0  # the app is for macOS; warpdrive update runs this everywhere
cd "$(dirname "$0")/.."
version=$(python3 warpdrive --version)   # the script is the one source
[ -n "$version" ] || { echo "no VERSION in warpdrive" >&2; exit 1; }
app=build/WarpDrive.app
rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
swiftc -O -swift-version 5 app/WarpDrive.swift -o "$app/Contents/MacOS/WarpDrive"
cat > "$app/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>dev.warpdrive.app</string>
  <key>CFBundleName</key><string>WarpDrive</string>
  <key>CFBundleExecutable</key><string>WarpDrive</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>CFBundleVersion</key><string>$version</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>LSUIElement</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>WarpDrive asks Rex to show the session you pick from its menu.</string>
</dict>
</plist>
EOF
codesign --force -s - "$app" >/dev/null 2>&1 || true   # ad-hoc: a copied bundle with a broken signature will not launch on Apple silicon
echo "built $app"
