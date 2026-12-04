#!/usr/bin/env bash
# Build OpenFlow.app then wrap it in a .dmg installer.
#
# Usage:
#   ./scripts/build_dmg.sh     # dev: signed with "OpenFlow Local Dev"
#   SIGN_ID="Developer ID Application: Name (TEAMID)" \
#   NOTARIZE=1 NOTARY_PROFILE=<notarytool profile> ./scripts/build_dmg.sh
#                              # release: Developer ID, notarized, stapled
#
# Requires:
#   - .venv with pyinstaller installed
#   - create-dmg (optional, nicer window layout); falls back to hdiutil
#
set -euo pipefail

if [[ "$(uname)" != "Darwin" ]]; then
    echo "OpenFlow ships macOS-only." >&2
    exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

VENV="${VENV:-.venv}"
if [[ ! -x "$VENV/bin/python" ]]; then
    echo "venv not found at $VENV — bootstrap with 'python -m venv .venv && .venv/bin/pip install -r requirements.txt'." >&2
    exit 1
fi

# Single source: pyproject.toml (openflow.spec reads the same values).
VERSION="$("$VENV/bin/python" -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')"

echo "==> Cleaning previous build"
rm -rf build dist

SIGN_IDENT="${SIGN_ID:-OpenFlow Local Dev}"
# The dev identity lives in its own keychain (scripts/setup_codesign.sh).
DEV_KEYCHAIN="$HOME/Library/Keychains/openflow-signing.keychain-db"
DEV_PASS="$HOME/.openflow/.build-keychain-pass"
if [[ -z "${SIGN_ID:-}" && -f "$DEV_KEYCHAIN" && -f "$DEV_PASS" ]]; then
    security unlock-keychain -p "$(cat "$DEV_PASS")" "$DEV_KEYCHAIN"
fi

echo "==> Building PyInstaller bundle"
OPENFLOW_SIGN_ID="$SIGN_IDENT" "$VENV/bin/pyinstaller" --noconfirm --clean openflow.spec

if [[ ! -d "dist/OpenFlow.app" ]]; then
    echo "PyInstaller did not produce dist/OpenFlow.app" >&2
    exit 1
fi

# Sign inside-out with Hardened Runtime + secure timestamp (what notarization
# requires). Default identity is the self-signed "OpenFlow Local Dev"; set
# SIGN_ID to a "Developer ID Application: ..." identity for a release.
# No --deep: it signs in the wrong order and drops entitlements.
APP="dist/OpenFlow.app"
if ! security find-identity -v -p codesigning | grep -qF "$SIGN_IDENT"; then
    if [[ -n "${SIGN_ID:-}" ]]; then
        echo "Signing identity not found: $SIGN_ID" >&2; exit 1
    fi
    echo "==> '$SIGN_IDENT' not found; leaving PyInstaller's ad-hoc signature"
    SIGN_IDENT=""
fi
# The self-signed dev identity has no timestamp authority access.
TS_FLAG="--timestamp"
[[ -z "${SIGN_ID:-}" ]] && TS_FLAG="--timestamp=none"
sign() { codesign --force --options runtime "$TS_FLAG" --sign "$SIGN_IDENT" "$@"; }

# Sparkle (auto-update): copied in after PyInstaller and signed in its own
# order (XPC services, Autoupdate, Updater.app, framework); the loops below
# skip it.
echo "==> Embedding Sparkle"
./scripts/embed_sparkle.sh "$APP" "$SIGN_IDENT" "$TS_FLAG"

if [[ -n "$SIGN_IDENT" ]]; then
    echo "==> Signing nested Mach-O files with: $SIGN_IDENT"
    # Every Mach-O file except the main executable, deepest paths first.
    while IFS= read -r f; do
        [[ "$f" == "$APP/Contents/MacOS/openflow" ]] && continue
        if file -b "$f" | grep -q "Mach-O"; then sign "$f" >/dev/null; fi
    done < <(find "$APP/Contents" -type f ! -path "*/_CodeSignature/*" \
             ! -path "*/Sparkle.framework/*" \
             | awk '{ print gsub("/","/") "\t" $0 }' | sort -rn | cut -f2-)
    # Then each framework bundle (its versioned dir), deepest first.
    while IFS= read -r fw; do
        v=$(find "$fw/Versions" -mindepth 1 -maxdepth 1 -type d ! -name Current 2>/dev/null | head -1)
        sign "${v:-$fw}" >/dev/null
    done < <(find "$APP/Contents" -name '*.framework' -type d ! -name Sparkle.framework \
             | awk '{ print gsub("/","/") "\t" $0 }' | sort -rn | cut -f2-)
    echo "==> Signing app bundle with entitlements"
    sign --entitlements entitlements.plist "$APP/Contents/MacOS/openflow"
    sign --entitlements entitlements.plist "$APP"
    echo "==> Verifying signature"
    codesign --verify --deep --strict --verbose=2 "$APP"
fi

# DMG
DMG="dist/OpenFlow-${VERSION}.dmg"
rm -f "$DMG"

if command -v create-dmg >/dev/null 2>&1; then
    echo "==> Building DMG (create-dmg): $DMG"
    create-dmg \
        --volname "OpenFlow ${VERSION}" \
        --window-pos 200 120 \
        --window-size 640 360 \
        --icon-size 96 \
        --icon "OpenFlow.app" 160 180 \
        --hide-extension "OpenFlow.app" \
        --app-drop-link 480 180 \
        --no-internet-enable \
        "$DMG" "$APP"
else
    echo "==> Building DMG (hdiutil): $DMG"
    STAGE="$(mktemp -d)"
    cp -R "$APP" "$STAGE/"
    ln -s /Applications "$STAGE/Applications"
    hdiutil create -quiet -volname "OpenFlow ${VERSION}" -srcfolder "$STAGE" \
        -ov -format UDZO "$DMG"
    rm -rf "$STAGE"
fi

if [[ -n "${SIGN_ID:-}" ]]; then
    echo "==> Signing DMG"
    codesign --force --timestamp --sign "$SIGN_ID" "$DMG"
fi

# Notarize the DMG (covers the app inside), then staple both.
if [[ "${NOTARIZE:-0}" == "1" ]]; then
    : "${SIGN_ID:?NOTARIZE=1 needs SIGN_ID (a Developer ID Application identity)}"
    : "${NOTARY_PROFILE:?set NOTARY_PROFILE to the notarytool keychain profile name}"
    echo "==> Notarizing $DMG"
    OUT="$(xcrun notarytool submit "$DMG" --keychain-profile "$NOTARY_PROFILE" --wait 2>&1)"
    echo "$OUT"
    if ! grep -q "status: Accepted" <<<"$OUT"; then
        ID="$(awk '/^ *id:/ {print $2; exit}' <<<"$OUT")"
        [[ -n "$ID" ]] && xcrun notarytool log "$ID" --keychain-profile "$NOTARY_PROFILE"
        echo "Notarization failed" >&2; exit 1
    fi
    xcrun stapler staple "$DMG"
    xcrun stapler staple "$APP"
    echo "==> Gatekeeper check"
    spctl -a -vvv -t open --context context:primary-signature "$DMG"
    spctl -a -vvv "$APP"
fi
echo "==> Done: $DMG"
