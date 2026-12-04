#!/usr/bin/env bash
# Build a signed, notarized OpenFlow release and its Sparkle appcast; with
# --publish, upload both to the GitHub release v<version>.
#
# Usage:
#   ./scripts/release.sh               # build + notarize + appcast (dist/release/)
#   ./scripts/release.sh --skip-build  # appcast only, from the existing dist DMG
#   ./scripts/release.sh --publish     # all of the above, then the GitHub release
#
# Nothing here bumps the version: set [project] version and
# [tool.openflow] build in pyproject.toml (and commit) first. build must
# grow by one for every release: Sparkle compares it (CFBundleVersion).
#
# Environment (defaults in brackets):
#   SIGN_ID         [Developer ID Application: Khush Mutha (K9GRC3HUFG)]
#   NOTARY_PROFILE  [notchdisk-notary]  notarytool keychain profile
#   SPARKLE_ACCOUNT [openflow]          keychain account of the EdDSA key
#
# Release notes: put docs/release-notes/<version>.md (or .html) in place
# and they are embedded in the appcast item.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

PUBLISH=0
BUILD=1
for arg in "$@"; do
    case "$arg" in
        --publish) PUBLISH=1 ;;
        --skip-build) BUILD=0 ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

GH_REPO="khush0030/OpenFlow"
FEED_URL="https://github.com/$GH_REPO/releases/latest/download/appcast.xml"
SIGN_ID="${SIGN_ID:-Developer ID Application: Khush Mutha (K9GRC3HUFG)}"
NOTARY_PROFILE="${NOTARY_PROFILE:-notchdisk-notary}"
SPARKLE_ACCOUNT="${SPARKLE_ACCOUNT:-openflow}"
PY="${VENV:-.venv}/bin/python"

read -r VERSION BUILD_NO < <("$PY" -c '
import tomllib
p = tomllib.load(open("pyproject.toml", "rb"))
print(p["project"]["version"], p["tool"]["openflow"]["build"])')
TAG="v$VERSION"
DMG="dist/OpenFlow-$VERSION.dmg"
DL_PREFIX="https://github.com/$GH_REPO/releases/download/$TAG/"
echo "==> OpenFlow $VERSION (build $BUILD_NO), tag $TAG"

if [[ "$PUBLISH" == 1 ]]; then
    if [[ -n "$(git status --porcelain)" ]]; then
        echo "Refusing to publish from a dirty tree (git status)." >&2; exit 1
    fi
    if [[ -z "$(git branch -r --contains HEAD 2>/dev/null)" ]]; then
        echo "HEAD isn't on the remote yet; push it first (the tag points at it)." >&2; exit 1
    fi
    gh auth status >/dev/null
fi

./scripts/fetch_sparkle.sh
SPARKLE_BIN="vendor/Sparkle/bin"

if [[ "$BUILD" == 1 ]]; then
    SIGN_ID="$SIGN_ID" NOTARIZE=1 NOTARY_PROFILE="$NOTARY_PROFILE" ./scripts/build_dmg.sh
fi
[[ -f "$DMG" ]] || { echo "missing $DMG" >&2; exit 1; }

# The DMG must carry what Sparkle checks on the client.
MNT="$(mktemp -d)"
hdiutil attach -quiet -nobrowse -readonly -mountpoint "$MNT" "$DMG"
PLIST="$MNT/OpenFlow.app/Contents/Info.plist"
got_v="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$PLIST")"
got_b="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$PLIST")"
got_key="$(/usr/libexec/PlistBuddy -c 'Print :SUPublicEDKey' "$PLIST")"
hdiutil detach -quiet "$MNT"
if [[ "$got_v" != "$VERSION" || "$got_b" != "$BUILD_NO" ]]; then
    echo "DMG app is $got_v ($got_b), expected $VERSION ($BUILD_NO)" >&2; exit 1
fi
want_key="$("$SPARKLE_BIN/generate_keys" --account "$SPARKLE_ACCOUNT" -p)"
if [[ "$got_key" != "$want_key" ]]; then
    echo "SUPublicEDKey in the app doesn't match the '$SPARKLE_ACCOUNT' key" >&2; exit 1
fi

# Appcast: start from the live feed so earlier releases stay listed.
STAGE="dist/release"
rm -rf "$STAGE"
mkdir -p "$STAGE"
cp "$DMG" "$STAGE/"
for ext in md html; do
    notes="docs/release-notes/$VERSION.$ext"
    [[ -f "$notes" ]] && cp "$notes" "$STAGE/OpenFlow-$VERSION.$ext"
done
if curl -fsSL -o "$STAGE/appcast.xml" "$FEED_URL" 2>/dev/null; then
    echo "==> Starting from the live appcast"
    # Re-releasing this version replaces its item instead of duplicating it.
    if grep -q "<sparkle:version>$BUILD_NO</sparkle:version>" "$STAGE/appcast.xml" \
       && ! grep -q "$DL_PREFIX" "$STAGE/appcast.xml"; then
        echo "Build $BUILD_NO is already in the live appcast for another version; raise [tool.openflow] build." >&2
        exit 1
    fi
else
    echo "==> No live appcast yet; starting a new one"
    rm -f "$STAGE/appcast.xml"
fi
"$SPARKLE_BIN/generate_appcast" --account "$SPARKLE_ACCOUNT" \
    --download-url-prefix "$DL_PREFIX" \
    --maximum-deltas 0 --maximum-versions 1000 \
    --embed-release-notes \
    "$STAGE"
APPCAST="$STAGE/appcast.xml"

echo "==> Checking the appcast"
xmllint --noout "$APPCAST"
"$PY" - "$APPCAST" "$BUILD_NO" "$DL_PREFIX" "$VERSION" <<'PYEOF'
import sys
import xml.etree.ElementTree as ET
path, build, prefix, version = sys.argv[1:]
SP = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
items = ET.parse(path).getroot().findall("./channel/item")
mine = [i for i in items if (i.findtext(f"{SP}version") or "") == build]
assert len(mine) == 1, f"expected one item for build {build}, found {len(mine)}"
item = mine[0]
assert item.findtext(f"{SP}shortVersionString") == version, "shortVersionString mismatch"
enc = item.find("enclosure")
url = enc.get("url")
assert url == f"{prefix}OpenFlow-{version}.dmg", f"bad url {url}"
assert enc.get(f"{SP}edSignature"), "no sparkle:edSignature"
assert int(enc.get("length")) > 0
print(f"    {len(items)} item(s); build {build} -> {url}")
PYEOF
SIG="$("$PY" - "$APPCAST" "$BUILD_NO" <<'PYEOF'
import sys
import xml.etree.ElementTree as ET
SP = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
for i in ET.parse(sys.argv[1]).getroot().findall("./channel/item"):
    if i.findtext(f"{SP}version") == sys.argv[2]:
        print(i.find("enclosure").get(f"{SP}edSignature"))
PYEOF
)"
"$SPARKLE_BIN/sign_update" --account "$SPARKLE_ACCOUNT" --verify "$STAGE/OpenFlow-$VERSION.dmg" "$SIG"
echo "==> EdDSA signature verified"
echo "==> Release files: $STAGE/OpenFlow-$VERSION.dmg, $APPCAST"

if [[ "$PUBLISH" != 1 ]]; then
    echo "==> Not published. Run again with --publish to upload to $TAG."
    exit 0
fi

echo "==> Publishing $TAG"
if gh release view "$TAG" --repo "$GH_REPO" >/dev/null 2>&1; then
    gh release upload "$TAG" --repo "$GH_REPO" --clobber \
        "$STAGE/OpenFlow-$VERSION.dmg" "$APPCAST"
else
    NOTES_ARGS=(--generate-notes)
    [[ -f "docs/release-notes/$VERSION.md" ]] && NOTES_ARGS=(--notes-file "docs/release-notes/$VERSION.md")
    gh release create "$TAG" --repo "$GH_REPO" --target "$(git rev-parse HEAD)" \
        --title "OpenFlow $VERSION" "${NOTES_ARGS[@]}" \
        "$STAGE/OpenFlow-$VERSION.dmg" "$APPCAST"
fi
echo "==> Published: https://github.com/$GH_REPO/releases/tag/$TAG"
