#!/usr/bin/env bash
# Copy Sparkle.framework into an app bundle and sign it inside-out.
#
# Usage: scripts/embed_sparkle.sh <App.app> [<signing identity> [<timestamp flag>]]
#   identity empty: copy only (keeps the Sparkle project's own signature)
#   timestamp flag: --timestamp (default) or --timestamp=none (dev identity)
#
# Order from Sparkle's docs ("Code signing" for apps that re-sign Sparkle):
# XPC services, Autoupdate, Updater.app, then the framework. Downloader.xpc
# keeps its entitlements. No --deep: it signs out of order.
set -euo pipefail

APP="${1:?usage: embed_sparkle.sh <App.app> [identity] [timestamp flag]}"
IDENT="${2:-}"
TS="${3:---timestamp}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

"$REPO_ROOT/scripts/fetch_sparkle.sh"
SRC="$REPO_ROOT/vendor/Sparkle/Sparkle.framework"
DEST="$APP/Contents/Frameworks/Sparkle.framework"
mkdir -p "$APP/Contents/Frameworks"
rm -rf "$DEST"
ditto "$SRC" "$DEST"          # ditto keeps the framework's symlinks

if [[ -n "$IDENT" ]]; then
    V="$DEST/Versions/B"
    s() { codesign --force --options runtime "$TS" --sign "$IDENT" "$@" >/dev/null; }
    s "$V/XPCServices/Installer.xpc"
    s --preserve-metadata=entitlements "$V/XPCServices/Downloader.xpc"
    s "$V/Autoupdate"
    s "$V/Updater.app"
    s "$DEST"
fi
codesign --verify --deep --strict "$DEST"
echo "==> Embedded Sparkle.framework${IDENT:+ (signed: $IDENT)}"
