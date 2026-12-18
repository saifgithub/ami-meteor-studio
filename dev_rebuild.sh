#!/bin/bash
# Quick test loop: quit the running app, rebuild it for this Mac (no .dmg), and open it.
#   ./dev_rebuild.sh            rebuild and open
#   ./dev_rebuild.sh --no-open  rebuild only
set -euo pipefail
cd "$(dirname "$0")"
ARCH=$(uname -m)
APP="dist/$ARCH/AMI Meteor Studio.app"

echo "== quitting AMI Meteor Studio"
osascript -e 'tell application "AMI Meteor Studio" to quit' >/dev/null 2>&1 || true
for _ in 1 2 3 4 5 6 7 8 9 10; do pgrep -f "AMI Meteor Studio.app/Contents/MacOS" >/dev/null || break; sleep 1; done
pkill -f "AMI Meteor Studio.app/Contents/MacOS" 2>/dev/null || true

START=$(date +%s)
NO_DMG=1 ./packaging/build_mac.sh "$ARCH" > build/dev_rebuild.log 2>&1 || {
  echo "== build failed; last lines of build/dev_rebuild.log:"; tail -25 build/dev_rebuild.log; exit 1; }
echo "== built in $(( $(date +%s) - START ))s: $APP"

[ "${1:-}" = "--no-open" ] || { open "$APP"; echo "== opened"; }
