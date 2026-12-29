#!/bin/bash
# build_macos.sh — build "Wax Digger.app" and package it into WaxDigger.dmg.
# Run on macOS with: pip install pyinstaller pillow flask pywebview "yandex-music[crypto]"
set -e

cd "$(dirname "$0")/.."   # repo root
APP="Wax Digger"

if [ ! -x packaging/bin/yt-dlp ] || [ ! -x packaging/bin/ffmpeg ]; then
  python3 packaging/fetch_binaries.py
fi
python3 packaging/make_icons.py
mkdir -p packaging/bin
if command -v go >/dev/null 2>&1; then
  (cd vendor/gofi && go build -o ../../packaging/bin/wax-gofi ./cmd/wax-gofi)
elif [ ! -x packaging/bin/wax-gofi ]; then
  echo "error: go is not installed and packaging/bin/wax-gofi is missing" >&2
  exit 1
fi

# Keep separately archived releases in dist when producing a fresh build.
rm -rf build "dist/$APP" "dist/$APP.app" "dist/dmg" "dist/WaxDigger.dmg"

# bundle whatever binaries fetch_binaries produced (yt-dlp, ffmpeg)
BIN_ARGS=()
for f in packaging/bin/*; do
  BIN_ARGS+=(--add-binary "$f:bin")
done

pyinstaller --noconfirm --windowed --name "$APP" \
  --icon packaging/icon.icns \
  --osx-bundle-identifier io.github.sukaslitno.waxdigger \
  --add-data "ytdlp-gui/templates:templates" \
  --add-data "packaging/app_icon.png:." \
  --add-data "vendor/gofi/LICENSE:licenses/gofi" \
  --collect-all webview \
  --collect-submodules yandex_music \
  --collect-submodules cryptography \
  --hidden-import providers \
  "${BIN_ARGS[@]}" \
  ytdlp-gui/app.py

# DMG with an Applications drag-target
STAGE="dist/dmg"
rm -rf "$STAGE"; mkdir -p "$STAGE"
cp -R "dist/$APP.app" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname "$APP" -srcfolder "$STAGE" -ov -format UDZO "dist/WaxDigger.dmg"

echo "✓ dist/WaxDigger.dmg"
