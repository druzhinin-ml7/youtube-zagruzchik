#!/bin/bash
# Сборка приложения и DMG.
# Нужны: venv (uv + Python 3.13 с pyinstaller и yt-dlp[default]), deps/ffmpeg, deps/ffprobe, deps/deno.
#   ./build_app.sh            — собрать
#   ./build_app.sh --publish  — собрать и выложить релиз на GitHub (версия берётся из APP_VERSION в app.py)
set -euo pipefail
H="$(cd "$(dirname "$0")" && pwd)"; cd "$H"
NAME="YouSave"
VERSION="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' app.py)"
REPO="druzhinin-ml7/youtube-zagruzchik"
ASSET="YouSave-$VERSION.dmg"
OLD_ASSET="YouTube-Zagruzchik-$VERSION.dmg"   # то же самое под старым именем: по нему ищут обновление версии до 1.3.4
echo "== Версия $VERSION"

rm -rf pyi dist
venv/bin/pyinstaller --noconfirm --clean --windowed --name "$NAME" \
  --osx-bundle-identifier local.youtube-downloader --icon "$H/icon/app.icns" --target-arch arm64 \
  --add-binary "$H/deps/ffmpeg:bin" --add-binary "$H/deps/ffprobe:bin" --add-binary "$H/deps/deno:bin" \
  --collect-all yt_dlp_ejs --collect-submodules yt_dlp --collect-data certifi \
  --add-data "$H/ui:ui" --hidden-import webview.platforms.cocoa --exclude-module tkinter \
  --workpath pyi --specpath pyi --distpath dist app.py

# номер версии в Info.plist (виден в Finder → «Свойства»), затем заново подписываем
PLIST="dist/$NAME.app/Contents/Info.plist"
plutil -replace CFBundleShortVersionString -string "$VERSION" "$PLIST"
plutil -replace CFBundleVersion -string "$VERSION" "$PLIST"
codesign --force --deep --sign - "dist/$NAME.app"
codesign --verify --deep "dist/$NAME.app"

# DMG: приложение + ярлык на «Программы» + инструкция
STAGE="$(mktemp -d)"
cp -R "dist/$NAME.app" "$STAGE/"
ln -s /Applications "$STAGE/Программы"
cp "$H/КАК УСТАНОВИТЬ.txt" "$STAGE/"
rm -f "../$NAME.dmg"
hdiutil create -volname "$NAME" -srcfolder "$STAGE" -fs HFS+ -format UDZO -ov "../$NAME.dmg"
rm -rf "$STAGE"

# копия с латинским именем для GitHub + контрольная сумма
mkdir -p release && rm -f release/*
cp "../$NAME.dmg" "release/$ASSET"
cp "../$NAME.dmg" "release/$OLD_ASSET"
(cd release && shasum -a 256 "$ASSET" "$OLD_ASSET" > SHA256SUMS)
echo "DMG: $(cd .. && pwd)/$NAME.dmg"
echo "Release files: $H/release"

if [ "${1:-}" = "--publish" ]; then
  NOTES="${RELEASE_NOTES:-Новая версия $VERSION}"
  gh release create "v$VERSION" "release/$ASSET" "release/$OLD_ASSET" release/SHA256SUMS \
    --repo "$REPO" --title "Версия $VERSION" --notes "$NOTES"
  echo "Published: https://github.com/$REPO/releases/tag/v$VERSION"
fi
