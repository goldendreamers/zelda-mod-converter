#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_BUNDLE="${1:-/Users/goldendreamers/Desktop/Zelda Mod Converter.app}"
MACOS_DIR="$APP_BUNDLE/Contents/MacOS"
RES_DIR="$APP_BUNDLE/Contents/Resources"
ICON_PNG="$SCRIPT_DIR/icon.png"

mkdir -p "$MACOS_DIR" "$RES_DIR"

ICON_PLIST=""
if [ -f "$ICON_PNG" ]; then
  ICONSET_DIR="$(mktemp -d "${TMPDIR:-/tmp}/zmc_icon.XXXXXX")/AppIcon.iconset"
  mkdir -p "$ICONSET_DIR"
  for sz in 16 32 128 256 512; do
    sips -z "$sz" "$sz" "$ICON_PNG" --out "$ICONSET_DIR/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -z "$sz2" "$sz2" "$ICON_PNG" --out "$ICONSET_DIR/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET_DIR" -o "$RES_DIR/AppIcon.icns"
  rm -rf "$(dirname "$ICONSET_DIR")"
  ICON_PLIST=$'  <key>CFBundleIconFile</key>\n  <string>AppIcon</string>'
fi

cat > "$APP_BUNDLE/Contents/Info.plist" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key>
  <string>ZeldaModConverter</string>
  <key>CFBundleIdentifier</key>
  <string>com.goldendreamers.zelda-mod-converter</string>
  <key>CFBundleName</key>
  <string>Zelda Mod Converter</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>0.1.0</string>
$ICON_PLIST
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
EOF

swiftc -O "$SCRIPT_DIR/ZeldaModConverter.swift" -framework Cocoa -o "$MACOS_DIR/ZeldaModConverter"
touch "$APP_BUNDLE"
echo "Built $APP_BUNDLE"
