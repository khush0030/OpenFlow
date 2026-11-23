"""`openflow key set/clear`: fast cleanup keys go to ~/.openflow/.env (a tmp file here)."""
from __future__ import annotations

import getpass
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import keyring
import keyring.errors
import pytest

import cli


@pytest.fixture
def store(monkeypatch):
    saved: dict[tuple[str, str], str] = {}

    def delete(service, user):
        if (service, user) not in saved:
            raise keyring.errors.PasswordDeleteError("missing")
        del saved[(service, user)]
    monkeypatch.setattr(keyring, "set_password",
                        lambda service, user, pw: saved.__setitem__((service, user), pw))
    monkeypatch.setattr(keyring, "delete_password", delete)
    # Never the real Keychain: `security` "fails", keys falls back to keyring.
    import keys
    monkeypatch.setattr(keys.subprocess, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1, "stderr": ""})())
    return saved


def run(*argv):
    args = cli.build_parser().parse_args(list(argv))
    return args.func(args)


def test_set_writes_the_env_file_owner_only(monkeypatch):
    import keys
    monkeypatch.setenv("OPENFLOW_GROQ_API_KEY", "x"); monkeypatch.delenv("OPENFLOW_GROQ_API_KEY")
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "  gsk-123 ")
    assert run("key", "set", "groq") == 0
    path = keys.env_file()
    assert path.read_text() == "OPENFLOW_GROQ_API_KEY=gsk-123\n"
    assert path.stat().st_mode & 0o777 == 0o600


def test_set_replaces_an_old_key_and_keeps_others(monkeypatch):
    import keys
    monkeypatch.setenv("OPENFLOW_GROQ_API_KEY", "x"); monkeypatch.delenv("OPENFLOW_GROQ_API_KEY")
    keys.env_file().write_text("SARVAM_API_KEY=sk\nOPENFLOW_GROQ_API_KEY=old\n")
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "new")
    assert run("key", "set", "groq") == 0
    assert keys.env_file().read_text() == "SARVAM_API_KEY=sk\nOPENFLOW_GROQ_API_KEY=new\n"


def test_set_never_touches_the_keychain(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("Keychain touched")
    monkeypatch.setenv("OPENFLOW_GROQ_API_KEY", "x"); monkeypatch.delenv("OPENFLOW_GROQ_API_KEY")
    monkeypatch.setattr(keyring, "set_password", boom)
    monkeypatch.setattr(keys, "save_shared", boom)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "gsk")
    assert run("key", "set", "groq") == 0


def test_empty_key_changes_nothing(monkeypatch):
    import keys
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "")
    assert run("key", "set", "anthropic") == 1
    assert not keys.env_file().exists()


def test_clear_removes_and_tolerates_missing(monkeypatch):
    import keys
    monkeypatch.setenv("OPENFLOW_ANTHROPIC_API_KEY", "x"); monkeypatch.delenv("OPENFLOW_ANTHROPIC_API_KEY")
    keys.env_file().write_text("SARVAM_API_KEY=sk\nOPENFLOW_ANTHROPIC_API_KEY=a\n")
    assert run("key", "clear", "anthropic") == 0
    assert keys.env_file().read_text() == "SARVAM_API_KEY=sk\n"
    assert run("key", "clear", "anthropic") == 0


def test_unknown_provider_is_rejected():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["key", "set", "openai"])


# -- the installed app can read what the CLI saved (2026-10-16) -----------------
# `key set` ran under the repo's Python, so only that Python was on the
# item's access list: /Applications/OpenFlow.app got -128 on every launch.

import keys


class Security:
    def __init__(self, rc=0):
        self.rc, self.calls = rc, []

    def __call__(self, argv, input=None, **kw):
        self.calls.append((argv, input))
        return type("P", (), {"returncode": self.rc, "stderr": "boom"})()


def test_save_shared_trusts_the_app_and_keeps_the_key_off_argv(monkeypatch):
    sec = Security()
    deleted = []
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: deleted.append((s, u)))
    assert keys.save_shared("openflow", "groq_api_key", "gsk-1", run=sec) is True
    argv, stdin = sec.calls[-1]
    assert argv[0] == "/usr/bin/security" and "add-generic-password" in argv
    assert str(keys.INSTALLED_APP) in argv and os.path.realpath(sys.executable) in argv
    assert "gsk-1" not in argv and stdin == "gsk-1\ngsk-1\n"
    assert deleted == [("openflow", "groq_api_key")]   # a fresh item, fresh access list


def test_save_shared_falls_back_to_keyring(monkeypatch, store):
    assert keys.save_shared("openflow", "groq_api_key", "gsk-2", run=Security(rc=1)) is False
    assert store == {("openflow", "groq_api_key"): "gsk-2"}


def test_save_shared_trusts_security_and_clears_an_old_item(monkeypatch):
    sec = Security()
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
    keys.save_shared("openflow", "groq_api_key", "gsk-5", run=sec)
    assert sec.calls[0][0][:2] == ["/usr/bin/security", "delete-generic-password"]
    add = sec.calls[-1][0]
    assert add[1] == "add-generic-password" and "/usr/bin/security" in add


def test_read_shared():
    ok = lambda argv, **kw: type("P", (), {"returncode": 0, "stdout": "gsk-6\n"})()
    no = lambda argv, **kw: type("P", (), {"returncode": 44, "stdout": ""})()
    assert keys.read_shared("openflow", "groq_api_key", run=ok) == "gsk-6"
    assert keys.read_shared("openflow", "groq_api_key", run=no) is None


def test_refused_keyring_read_falls_back_to_security(monkeypatch):
    import sarvam
    def refused(s, u):
        raise RuntimeError("(-128, 'Keychain Access Denied')")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr(sarvam, "load_env", lambda: None)
    monkeypatch.setattr(keyring, "get_password", refused)
    monkeypatch.setattr(keys, "read_shared", lambda s, u: "gsk-7")
    monkeypatch.setattr(sarvam, "_from_env_files", lambda env: None)
    monkeypatch.setenv("OPENFLOW_KEYCHAIN", "1")
    assert sarvam.lookup_api_key("GROQ_API_KEY", "groq_api_key") == ("gsk-7", "keychain", None)


def test_keychain_is_never_read_unless_opted_in(monkeypatch):
    import sarvam
    def boom(*a):
        raise AssertionError("Keychain read")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr(sarvam, "load_env", lambda: None)
    monkeypatch.setattr(sarvam, "_from_env_files", lambda env: None)
    monkeypatch.setattr(keyring, "get_password", boom)
    monkeypatch.setattr(keys, "read_shared", boom)
    assert sarvam.lookup_api_key("GROQ_API_KEY", "groq_api_key") == (None, None, None)


def test_env_file_wins_over_the_keychain(monkeypatch):
    import sarvam
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("OPENFLOW_KEYCHAIN", "1")
    monkeypatch.setattr(sarvam, "load_env", lambda: None)
    monkeypatch.setattr(sarvam, "_from_env_files", lambda env: "gsk-file")
    monkeypatch.setattr(keyring, "get_password", lambda s, u: "gsk-kc")
    assert sarvam.lookup_api_key("GROQ_API_KEY", "groq_api_key")[:2] == ("gsk-file", ".env")
