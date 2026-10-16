"""`openflow key set/clear`: fast cleanup keys go to the Keychain (faked)."""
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


def test_set_stores_under_the_provider_account(store, monkeypatch):
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "  gsk-123 ")
    assert run("key", "set", "groq") == 0
    assert store == {("openflow", "groq_api_key"): "gsk-123"}


def test_empty_key_changes_nothing(store, monkeypatch):
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "")
    assert run("key", "set", "anthropic") == 1
    assert store == {}


def test_clear_removes_and_tolerates_missing(store):
    store[("openflow", "anthropic_api_key")] = "sk"
    assert run("key", "clear", "anthropic") == 0
    assert store == {}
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


def test_set_shares_the_key_with_the_app(monkeypatch, store):
    shared = []
    monkeypatch.setattr(keys, "save_shared", lambda s, u, k, **kw: shared.append((s, u, k)) or True)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "gsk-3")
    assert run("key", "set", "groq") == 0
    assert shared == [("openflow", "groq_api_key", "gsk-3")]


def test_repair_resaves_the_stored_key(monkeypatch, store):
    shared = []
    monkeypatch.setattr(keyring, "get_password", lambda s, u: "gsk-4")
    monkeypatch.setattr(keys, "save_shared", lambda s, u, k, **kw: shared.append((s, u, k)) or True)
    assert run("key", "repair", "groq") == 0
    assert shared == [("openflow", "groq_api_key", "gsk-4")]


def test_repair_without_a_key_says_so(monkeypatch, store):
    monkeypatch.setattr(keyring, "get_password", lambda s, u: None)
    assert run("key", "repair", "groq") == 1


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
    assert sarvam.lookup_api_key("GROQ_API_KEY", "groq_api_key") == ("gsk-7", "keychain", None)
