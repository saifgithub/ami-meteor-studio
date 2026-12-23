#!/bin/bash
# Build "AMI Meteor Studio.app" and a .dmg for Apple Silicon (arm64) and/or Intel (x86_64).
#   ./packaging/build_mac.sh [arm64|x86_64|all]     (default arm64)
#
# arm64  : venv .venv-build          (native)
# x86_64 : venv .venv-build-x86_64   (created with the Intel python, everything runs under `arch -x86_64`,
#          so x86_64 wheels are installed; works on Apple Silicon through Rosetta 2)
#
# Output: dist/<arch>/AMI Meteor Studio.app and dist/AMI-Meteor-Studio-<version>-<arch>.dmg
#
# Signing (same for both archs):
#   DEVELOPER_ID="Developer ID Application: Name (TEAMID)" ./packaging/build_mac.sh all
#                                                 hardened-runtime signed app + signed dmg
#   ... NOTARY_PROFILE=profile-name               also notarize + staple (profile from
#                                                 `xcrun notarytool store-credentials`)
# Without DEVELOPER_ID the app and dmg are ad-hoc signed.
# Env: PYTHON=/path/to/python overrides the arm64 venv python. When a venv has to be created, the base
#      Python is ARM_PYTHON / INTEL_PYTHON, else /usr/local/bin/python3 resp. python3-intel64, else python3.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$PWD
VERSION=$(grep -m1 '^version' pyproject.toml | sed 's/.*"\(.*\)".*/\1/')
ENT=packaging/entitlements.plist
DEPS=(numpy scipy fastapi uvicorn pillow lz4 zstandard pyinstaller pywebview)

build_one() {
  local ARCH=$1 VENV PY RUN
  case "$ARCH" in
    arm64)  VENV=$ROOT/.venv-build;        RUN=(arch -arm64) ;;
    x86_64) VENV=$ROOT/.venv-build-x86_64; RUN=(arch -x86_64) ;;
    *) echo "unknown architecture: $ARCH (use arm64, x86_64 or all)" >&2; exit 2 ;;
  esac
  PY="$VENV/bin/python"
  [ "$ARCH" = arm64 ] && [ -n "${PYTHON:-}" ] && PY=$PYTHON
  if [ ! -x "$PY" ]; then
    echo "== creating $VENV"
    local BASE
    if [ "$ARCH" = x86_64 ]; then
      BASE=${INTEL_PYTHON:-}
      [ -z "$BASE" ] && [ -x /usr/local/bin/python3-intel64 ] && BASE=/usr/local/bin/python3-intel64
    else
      BASE=${ARM_PYTHON:-}
      [ -z "$BASE" ] && [ -x /usr/local/bin/python3 ] && BASE=/usr/local/bin/python3
    fi
    BASE=${BASE:-python3}      # CI runners: the python3 on PATH (arm64 or Intel host)
    "${RUN[@]}" "$BASE" -m venv "$VENV"
    "${RUN[@]}" "$PY" -m pip install --upgrade pip
    "${RUN[@]}" "$PY" -m pip install --only-binary=:all: "${DEPS[@]}"
  fi
  # camera raw files: rawpy publishes no Intel Mac wheel, so that build goes without raw support
  if [ "$ARCH" = arm64 ] && ! "${RUN[@]}" "$PY" -c 'import rawpy' 2>/dev/null; then
    "${RUN[@]}" "$PY" -m pip install --only-binary=:all: "rawpy>=0.28.0"    # also into a venv made before raw support
  fi
  # the interpreter must really run as the target architecture
  [ "$("${RUN[@]}" "$PY" -c 'import platform;print(platform.machine())')" = "$ARCH" ] || { echo "$PY is not $ARCH" >&2; exit 1; }

  # lowest macOS that every bundled wheel supports = highest macosx_X_Y tag among installed wheels
  local MIN_OS
  MIN_OS=$("${RUN[@]}" "$PY" - "$ARCH" <<'PYEOF'
import glob, re, site, sys
arch = sys.argv[1]
best = (10, 13)
for d in glob.glob(site.getsitepackages()[0] + "/*.dist-info/WHEEL"):
    for line in open(d):
        m = re.match(r"Tag: .*-macosx_(\d+)_(\d+)_(\w+)", line)
        if m and (m.group(3) in (arch, "universal2")):
            best = max(best, (int(m.group(1)), int(m.group(2))))
print("%d.%d" % best)
PYEOF
)
  echo "== $ARCH: LSMinimumSystemVersion $MIN_OS"

  local OUT="dist/$ARCH" WORK="build/$ARCH"
  local APP="$OUT/AMI Meteor Studio.app"
  local DMG="dist/AMI-Meteor-Studio-$VERSION-$ARCH.dmg"
  [ -f packaging/AppIcon.icns ] || "$PY" packaging/make_icon.py
  rm -rf "$WORK" "$OUT" "$DMG"
  AMI_TARGET_ARCH=$ARCH AMI_MIN_OS=$MIN_OS "${RUN[@]}" "$PY" -m PyInstaller --noconfirm --clean \
    --distpath "$OUT" --workpath "$WORK" packaging/ami_meteor_studio.spec

  if [ -n "${DEVELOPER_ID:-}" ]; then
    echo "== signing with: $DEVELOPER_ID"
    # sign every Mach-O inside first (deepest first), then the bundle, all with hardened runtime
    find "$APP" -type f \( -name '*.so' -o -name '*.dylib' -o -perm +111 \) ! -path "$APP/Contents/MacOS/AMI Meteor Studio" -print0 |
      while IFS= read -r -d '' f; do
        if file "$f" | grep -q 'Mach-O'; then
          codesign --force --timestamp --options runtime --entitlements "$ENT" -s "$DEVELOPER_ID" "$f"
        fi
      done
    codesign --force --timestamp --options runtime --entitlements "$ENT" -s "$DEVELOPER_ID" "$APP"
  else
    echo "== no DEVELOPER_ID: ad-hoc signing (runs on this Mac; other Macs need right-click > Open)"
    codesign --force --deep -s - "$APP"
  fi
  codesign --verify --deep --strict "$APP" && echo "signature OK ($ARCH)"

  if [ -n "${NO_DMG:-}" ]; then du -sh "$APP"; return; fi
  local STAGE
  STAGE=$(mktemp -d)
  cp -R "$APP" "$STAGE/"
  ln -s /Applications "$STAGE/Applications"
  hdiutil create -volname "AMI Meteor Studio $ARCH" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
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
}

TARGET=${1:-arm64}
case "$TARGET" in
  all) build_one arm64; build_one x86_64 ;;
  *)   build_one "$TARGET" ;;
esac
