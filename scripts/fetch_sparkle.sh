#!/usr/bin/env bash
# Download the pinned Sparkle 2 release into vendor/Sparkle (gitignored) and
# check its SHA-256. Gives the build Sparkle.framework and the release
# scripts generate_keys / generate_appcast / sign_update (vendor/Sparkle/bin).
#
# Usage: ./scripts/fetch_sparkle.sh      # no-op when the pinned version is there
#
# To upgrade: change SPARKLE_VERSION and SPARKLE_SHA256 (the digest GitHub
# lists for Sparkle-<version>.tar.xz on the release page).
set -euo pipefail

SPARKLE_VERSION="2.10.1"
SPARKLE_SHA256="1a856d2a9edb8e628de88121d7be04cf0e2167f8641650b78fca00b14244cf27"
URL="https://github.com/sparkle-project/Sparkle/releases/download/${SPARKLE_VERSION}/Sparkle-${SPARKLE_VERSION}.tar.xz"

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$REPO_ROOT/vendor/Sparkle"
STAMP="$DEST/.version"

if [[ -f "$STAMP" && "$(cat "$STAMP")" == "$SPARKLE_VERSION" \
      && -d "$DEST/Sparkle.framework" && -x "$DEST/bin/sign_update" ]]; then
    exit 0
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
echo "==> Downloading Sparkle $SPARKLE_VERSION"
curl -fsSL --retry 3 -o "$TMP/sparkle.tar.xz" "$URL"
GOT="$(shasum -a 256 "$TMP/sparkle.tar.xz" | awk '{print $1}')"
if [[ "$GOT" != "$SPARKLE_SHA256" ]]; then
    echo "Sparkle checksum mismatch: expected $SPARKLE_SHA256, got $GOT" >&2
    exit 1
fi
mkdir -p "$TMP/x"
tar -xJf "$TMP/sparkle.tar.xz" -C "$TMP/x"
# The release is signed by the Sparkle project; refuse anything that isn't.
codesign --verify --deep --strict "$TMP/x/Sparkle.framework"
rm -rf "$DEST"
mkdir -p "$(dirname "$DEST")"
mv "$TMP/x" "$DEST"
echo "$SPARKLE_VERSION" > "$STAMP"
echo "==> Sparkle $SPARKLE_VERSION in vendor/Sparkle"
