#!/bin/bash
# Build "AMI Meteor Studio.app" and a .dmg.
#   ./packaging/build_mac.sh                      unsigned (ad-hoc signed) app + dmg
#   DEVELOPER_ID="Developer ID Application: Name (TEAMID)" ./packaging/build_mac.sh
#                                                 hardened-runtime signed app + signed dmg
#   ... NOTARY_PROFILE=profile-name               also notarize + staple (profile from
#                                                 `xcrun notarytool store-credentials`)
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$PWD
PY="${PYTHON:-$ROOT/.venv-build/bin/python}"
APP="dist/AMI Meteor Studio.app"
VERSION=$(grep -m1 '^version' pyproject.toml | sed 's/.*"\(.*\)".*/\1/')
DMG="dist/AMI-Meteor-Studio-$VERSION-arm64.dmg"
ENT=packaging/entitlements.plist

[ -f packaging/AppIcon.icns ] || "$PY" packaging/make_icon.py
rm -rf build "dist/AMI Meteor Studio" "$APP" "$DMG"
"$PY" -m PyInstaller --noconfirm --clean --distpath dist --workpath build packaging/ami_meteor_studio.spec

if [ -n "${DEVELOPER_ID:-}" ]; then
  echo "== signing with: $DEVELOPER_ID"
  # sign every Mach-O inside first (deepest first), then the bundle, all with hardened runtime
  find "$APP" -type f \( -name '*.so' -o -name '*.dylib' -o -perm +111 \) ! -path "$APP/Contents/MacOS/AMI Meteor Studio" -print0 |
    while IFS= read -r -d '' f; do
      file "$f" | grep -q 'Mach-O' && codesign --force --timestamp --options runtime --entitlements "$ENT" -s "$DEVELOPER_ID" "$f"
    done
  codesign --force --timestamp --options runtime --entitlements "$ENT" -s "$DEVELOPER_ID" "$APP"
else
  echo "== no DEVELOPER_ID: ad-hoc signing (runs on this Mac; other Macs need right-click > Open)"
  codesign --force --deep -s - "$APP"
fi
codesign --verify --deep --strict "$APP" && echo "signature OK"

STAGE=$(mktemp -d)
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname "AMI Meteor Studio" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
rm -rf "$STAGE"
if [ -n "${DEVELOPER_ID:-}" ]; then
  codesign --force --timestamp -s "$DEVELOPER_ID" "$DMG"
  if [ -n "${NOTARY_PROFILE:-}" ]; then
    xcrun notarytool submit "$DMG" --keychain-profile "$NOTARY_PROFILE" --wait
    xcrun stapler staple "$DMG"
    xcrun stapler validate "$DMG"
  fi
else
  codesign --force -s - "$DMG" || true
fi
du -sh "$APP" "$DMG"
