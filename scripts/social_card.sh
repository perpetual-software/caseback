#!/bin/sh
# Render the GitHub social preview (docs/social/card.png, 1280x640) from docs/social/card.html
# with headless Chrome. Upload the PNG under the repo's Settings > General > Social preview.
set -eu
cd "$(dirname "$0")/.."
chrome="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
profile="$(mktemp -d)"
trap 'rm -rf "$profile"' EXIT
"$chrome" --headless --disable-gpu --hide-scrollbars --force-device-scale-factor=1 \
  --user-data-dir="$profile" --window-size=1280,640 --allow-file-access-from-files \
  --screenshot="$PWD/docs/social/card.png" "file://$PWD/docs/social/card.html" 2>/dev/null
echo "wrote docs/social/card.png"
