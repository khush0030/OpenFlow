"""Provider keys for the fallbacks, read once at start-up (reliability
audit 2026-10-11, §1.6, §3.8).

The Groq and Anthropic keys back the speech and cleanup fallbacks. They used
to be read from the Keychain lazily, in the middle of a dictation: a Keychain
prompt then held up the pipeline, and a denied read (-128, the bundle's
signature not on the item's access list) was reported as "no Groq key". Now
the daemon reads them on a background thread at launch, so any Keychain
prompt shows then, keeps the result for the whole run, and says what
actually went wrong.

Since 2026-10-21 keys live in ~/.openflow/.env (owner-only) and the
Keychain is not touched unless OPENFLOW_KEYCHAIN=1: every rebuilt bundle has
a new signature, so macOS asked for the login password once per key on each
launch, and the user can't give it.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from login_item import INSTALLED_APP

def keychain_enabled() -> bool:
    """The Keychain is opt-in (OPENFLOW_KEYCHAIN=1); keys live in .env."""
    return os.environ.get("OPENFLOW_KEYCHAIN", "").strip().lower() in ("1", "true", "yes")


def env_file() -> Path:
    import config
    return Path(config.CONFIG_DIR) / ".env"


def save_env(env: str, key: str, *, path: Path | None = None) -> Path:
    """Write ENV=key into ~/.openflow/.env (replacing any old line), owner-only."""
    path = path or env_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [ln for ln in lines if ln.split("=", 1)[0].strip() != env]
    lines.append(f"{env}={key}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.environ[env] = key
    return path


def remove_env(env: str, *, path: Path | None = None) -> bool:
    """Drop ENV from ~/.openflow/.env. False if it wasn't there."""
    path = path or env_file()
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").splitlines()
    kept = [ln for ln in lines if ln.split("=", 1)[0].strip() != env]
    if len(kept) == len(lines):
        return False
    path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    os.chmod(path, 0o600)
    os.environ.pop(env, None)
    return True


LABELS = {"groq": "Groq", "anthropic": "Anthropic", "sarvam": "Sarvam",
          "elevenlabs": "ElevenLabs"}
# How long a dictation waits for the start-up read before going without.
READY_WAIT_S = 3.0

Lookup = Callable[[str, str], "tuple[str | None, str | None, str | None]"]


SECURITY = "/usr/bin/security"


def read_shared(service: str, user: str, *, run=None) -> str | None:
    """A key saved by save_shared, read through /usr/bin/security (on the
    item's access list, and an Apple tool, so a rebuilt app isn't refused).
    None if it isn't there or can't be read; never prompts."""
    try:
        p = (run or subprocess.run)([SECURITY, "find-generic-password", "-s", service,
                                     "-a", user, "-w"],
                                    text=True, capture_output=True, timeout=10)
    except Exception:
        return None
    return (p.stdout or "").strip() or None if p.returncode == 0 else None


def save_shared(service: str, user: str, key: str, *, run=None) -> bool:
    """Save a key to the Keychain readable by both this program and the
    installed app. keyring trusts only the program that saved it, so a key
    saved from the repo's Python was refused to /Applications/OpenFlow.app
    (-128) on every launch (2026-10-16). The item is made afresh with both
    on its access list; the key goes to `security` on stdin, never argv.
    False: `security` failed and keyring saved it (this program only)."""
    import keyring
    try:
        keyring.delete_password(service, user)
    except Exception:
        pass
    try:   # an item keyring can't touch (made by `security` earlier)
        (run or subprocess.run)([SECURITY, "delete-generic-password", "-s", service,
                                 "-a", user], text=True, capture_output=True, timeout=10)
    except Exception:
        pass
    # /usr/bin/security too: the app reads through it (read_shared). The
    # app's own entry isn't enough: without a team ID its signature is a
    # per-build hash, so each deploy was refused again.
    trusted = {os.path.realpath(sys.executable), str(INSTALLED_APP), SECURITY}
    argv = [SECURITY, "add-generic-password", "-U", "-s", service, "-a", user]
    for app in sorted(trusted):
        argv += ["-T", app]
    argv.append("-w")
    try:
        p = (run or subprocess.run)(argv, input=f"{key}\n{key}\n", text=True,
                                    capture_output=True, timeout=15)
        if p.returncode == 0:
            return True
        print(f"[keys] security add-generic-password failed: {p.stderr}".strip(), flush=True)
    except Exception as e:
        print(f"[keys] security add-generic-password failed: {e}", flush=True)
    keyring.set_password(service, user, key)
    return False


@dataclass(frozen=True)
class KeyResult:
    name: str               # "groq", "anthropic", "sarvam"
    env: str                # its OpenFlow env var
    keyring_user: str       # its Keychain account (service "openflow")
    key: str | None
    source: str | None      # "env", "keychain", ".env"
    keychain_error: str | None

    @property
    def found(self) -> bool:
        return bool(self.key)

    @property
    def denied(self) -> bool:
        """The Keychain refused (it may well hold the key)."""
        return not self.found and bool(self.keychain_error)

    def problem(self) -> str:
        """Why there is no key, in plain words ("" when there is one)."""
        label = LABELS.get(self.name, self.name)
        if self.found:
            return ""
        if self.denied:
            # Only reachable with OPENFLOW_KEYCHAIN=1.
            return (f"{label} key: the Keychain refused to give it to OpenFlow "
                    f"({keychain_reason(self.keychain_error)}). Open Keychain Access, "
                    f"find \"openflow\" › {self.keyring_user} and allow OpenFlow, "
                    f"or save the key again (`openflow key set {self.name}`)")
        return (f"no {label} key ({self.env} in ~/.openflow/.env; "
                f"`openflow key set {self.name}`)")


def keychain_reason(error: str | None) -> str:
    """A Keychain error in a few words: -128 is a cancelled or denied
    access prompt, the case the audit found."""
    e = str(error or "")
    if "-128" in e or "denied" in e.lower():
        return "access denied, -128"
    if "-25293" in e:
        return "Keychain locked or wrong password, -25293"
    return e[:120] or "unknown error"


def fallback_refs(cfg: dict | None) -> dict[str, tuple[str, str]]:
    """{name: (env var, Keychain account)} for every key a fallback can
    use, honouring [cleanup] *_api_key_env and [sarvam] api_key_env."""
    from config import DEFAULTS
    from llm import FAST_PROVIDERS
    cfg = cfg or {}
    c = {**DEFAULTS["cleanup"], **(cfg.get("cleanup") or {})}
    s = {**DEFAULTS["sarvam"], **(cfg.get("sarvam") or {})}
    refs = {name: (c.get(f"{name}_api_key_env") or spec["env"], spec["keyring_user"])
            for name, spec in FAST_PROVIDERS.items()}
    refs["sarvam"] = (s["api_key_env"], "sarvam_api_key")
    # Only when [stt] stream_provider asks for it (read at launch like the rest).
    t = {**DEFAULTS["stt"], **(cfg.get("stt") or {})}
    if str(t.get("stream_provider", "")).strip().lower() == "elevenlabs":
        refs["elevenlabs"] = (t["elevenlabs_api_key_env"], "elevenlabs_api_key")
    return refs


def lookup(name: str, env: str, keyring_user: str, *, find: Lookup | None = None) -> KeyResult:
    if find is None:
        from sarvam import lookup_api_key as find
    try:
        key, source, err = find(env, keyring_user)
    except Exception as e:
        key, source, err = None, None, str(e) or type(e).__name__
    return KeyResult(name, env, keyring_user, key, source, err)


def check_all(cfg: dict | None, *, find: Lookup | None = None) -> dict[str, KeyResult]:
    """Look every fallback key up now (may show a Keychain prompt)."""
    return {name: lookup(name, env, user, find=find)
            for name, (env, user) in fallback_refs(cfg).items()}


class KeyCache:
    """The daemon's keys: read once by start() (background thread), then
    served by find(), which has find_api_key's signature, so the providers
    take it as their `find`/`find_key`. A key it never read is looked up
    live as before."""

    def __init__(self, *, find: Lookup | None = None,
                 live: Callable[[str, str], str | None] | None = None) -> None:
        self._find = find
        self._live = live
        self._results: dict[str, KeyResult] = {}
        self._by_ref: dict[tuple[str, str], KeyResult] = {}
        self._ready = threading.Event()
        self._lock = threading.Lock()

    def start(self, cfg: dict | None) -> None:
        threading.Thread(target=self.resolve, args=(cfg,), name="keys-read",
                         daemon=True).start()

    def resolve(self, cfg: dict | None) -> dict[str, KeyResult]:
        try:
            results = check_all(cfg, find=self._find)
        except Exception as e:
            print(f"[keys] reading provider keys failed: {e}", flush=True)
            results = {}
        with self._lock:
            self._results = results
            self._by_ref = {(r.env, r.keyring_user): r for r in results.values()}
        self._ready.set()
        print("[keys] " + summary(results), flush=True)
        return results

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._ready.wait(READY_WAIT_S if timeout is None else timeout)

    def result(self, name: str) -> KeyResult | None:
        self.wait()
        with self._lock:
            return self._results.get(name)

    def results(self) -> dict[str, KeyResult]:
        with self._lock:
            return dict(self._results)

    def find(self, api_key_env: str, keyring_user: str) -> str | None:
        if not self.wait():
            print(f"[keys] start-up key read still running; going without {keyring_user}",
                  flush=True)
            return None
        with self._lock:
            r = self._by_ref.get((api_key_env, keyring_user))
        if r is not None:
            return r.key
        live = self._live
        if live is None:
            from sarvam import find_api_key as live
        return live(api_key_env, keyring_user)


def summary(results: dict[str, KeyResult]) -> str:
    """One log line: where each key came from, or why it's missing."""
    parts = []
    for name, r in results.items():
        label = LABELS.get(name, name)
        if r.found:
            parts.append(f"{label}: {r.source}")
        elif r.denied:
            parts.append(f"{label}: Keychain refused ({keychain_reason(r.keychain_error)})")
        else:
            parts.append(f"{label}: none")
    return ", ".join(parts) if parts else "no keys checked"


def fallback_stt(cfg: dict | None, cache: KeyCache):
    """The daemon's Groq Whisper factory (transcribe.Transcriber.fallback):
    the provider, None when [failover] stt is off, and otherwise an error
    that names the real reason (no key, or the Keychain refused)."""
    import groq_stt
    if not groq_stt.enabled(cfg):
        return None
    provider = groq_stt.from_config(cfg, find=cache.find)
    if provider is not None:
        return provider
    r = cache.result("groq")
    reason = r.problem() if r is not None else "Groq key not read yet"
    raise RuntimeError(f"no fallback STT: {reason}")


def elevenlabs_key(cfg: dict | None, cache: KeyCache | None = None) -> str | None:
    """The ElevenLabs key for [stt] stream_provider = "elevenlabs":
    OPENFLOW_ELEVENLABS_API_KEY from the environment or ~/.openflow/.env
    (the Keychain only with OPENFLOW_KEYCHAIN=1). None if it isn't set."""
    import elevenlabs_stt
    return elevenlabs_stt.find_key(cfg, find=cache.find if cache is not None else None)


# The running daemon's cache, for the doctor checks it serves over the
# control socket (they then report what the daemon itself sees).
current: KeyCache | None = None
