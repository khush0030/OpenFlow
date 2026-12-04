# Sourced by the build scripts. Puts the OpenFlow signing keychain on the
# user search list only for the duration of a build, then restores the list.
#
# Why: a keychain left on the search list stays locked after a reboot (its
# password isn't the login password), so every app that searches keychains
# prompts for its password. Keeping it off the list between builds avoids that.

SIGNING_KEYCHAIN="$HOME/Library/Keychains/openflow-signing.keychain-db"
SIGNING_PASS_FILE="$HOME/.openflow/.build-keychain-pass"

# Usage: use_signing_keychain  (requires both files to exist)
use_signing_keychain() {
  security unlock-keychain -p "$(cat "$SIGNING_PASS_FILE")" "$SIGNING_KEYCHAIN"
  _ORIG_KEYCHAINS=$(security list-keychains -d user | tr -d '"' | grep -v "$SIGNING_KEYCHAIN" || true)
  # shellcheck disable=SC2086
  security list-keychains -d user -s "$SIGNING_KEYCHAIN" $_ORIG_KEYCHAINS
  trap 'release_signing_keychain' EXIT
}

release_signing_keychain() {
  # shellcheck disable=SC2086
  security list-keychains -d user -s $_ORIG_KEYCHAINS
  security lock-keychain "$SIGNING_KEYCHAIN" 2>/dev/null || true
}
