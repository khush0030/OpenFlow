"""The hub imports its pages by name (importlib), which PyInstaller can't
follow: a page missing from openflow.spec's hidden imports is missing from
the app (2026-11-17: Health shipped as "page unavailable")."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_every_hub_page_is_in_the_spec():
    spec = (ROOT / "openflow.spec").read_text()
    m = re.search(r'ui\.hub\.pages\.\{p\}" for p in\s*\(([^)]*)\)', spec)
    assert m, "openflow.spec no longer lists hub pages the expected way"
    listed = set(re.findall(r'"(\w+)"', m.group(1)))
    pages = {p.stem for p in (ROOT / "ui/hub/pages").glob("*.py") if not p.stem.startswith("_")}
    assert pages - listed == set()
