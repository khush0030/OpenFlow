"""Which app (and, in a browser, which site) a dictation goes into.

The cleanup prompts, auto-formatting and [apps.tones] key on the app's name
(prompts.APP_KINDS). In a browser that name is just "Google Chrome", while
the text is going into Gmail, WhatsApp Web or ChatGPT. The front window's
title says which: it is read over Accessibility at key-down (cheap, and it
works in Chrome, whose page tree is unreadable until built), and matched
against known sites. Only the site's name ever leaves this module; the
title stays in memory for the take.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Browsers whose window title is the page's title (plus " - Google Chrome").
BROWSER_BUNDLES = frozenset({
    "com.google.Chrome", "com.google.Chrome.canary", "com.google.Chrome.beta",
    "com.brave.Browser", "com.microsoft.edgemac", "company.thebrowser.Browser",
    "com.vivaldi.Vivaldi", "org.chromium.Chromium", "com.operasoftware.Opera",
    "com.apple.Safari", "com.apple.SafariTechnologyPreview", "org.mozilla.firefox",
    "app.zen-browser.zen", "com.kagi.kagimacOS",
})
BROWSER_NAMES = frozenset({
    "google chrome", "chrome", "brave browser", "microsoft edge", "arc", "vivaldi",
    "chromium", "opera", "safari", "firefox", "zen", "orion", "comet", "dia",
})

# What browsers append to the page title (and Chrome's " - <profile>").
_BROWSER_SUFFIX = re.compile(
    r"\s+[-–—]\s+(Google Chrome|Brave|Microsoft ?Edge|Microsoft Edge|Vivaldi|"
    r"Chromium|Opera|Safari|Mozilla Firefox|Firefox|Arc)\b.*$", re.I)

# Site -> pattern on the page title (after the browser suffix is dropped).
# Anchored on how each site titles its pages, so a page that merely
# mentions "Claude" or "Slack" in its headline doesn't count.
_SEP = r"(?:^|\s[-–—|·•]\s)"
SITES: tuple[tuple[str, re.Pattern], ...] = tuple(
    (name, re.compile(pat, re.I)) for name, pat in (
        ("Gmail", rf"{_SEP}Gmail\s*$|@gmail\.com\b"),
        ("Outlook", rf"{_SEP}Outlook\s*$|^(Mail|Inbox)\s[-–—]\s.*Outlook"),
        ("WhatsApp", r"^(\(\d+\)\s*)?WhatsApp(\s|$)"),
        ("Slack", rf"{_SEP}Slack\s*$|^Slack\s*[|-]"),
        ("Discord", rf"{_SEP}Discord\s*$|^Discord\s*[|-]"),
        ("Telegram", r"^Telegram( Web)?(\s|$)"),
        ("Messenger", rf"^(\(\d+\)\s*)?Messenger(\s|$)|{_SEP}Messenger\s*$"),
        ("LinkedIn", rf"^(\(\d+\)\s*)?Messaging\s*\|\s*LinkedIn|{_SEP}LinkedIn\s*$"),
        ("ChatGPT", rf"^ChatGPT(\s|$)|{_SEP}ChatGPT\s*$"),
        ("Claude", rf"^Claude\s*$|{_SEP}Claude\s*$"),
        ("Gemini", rf"^(Google\s)?Gemini\s*$|{_SEP}(Google\s)?Gemini\s*$"),
        ("Perplexity", rf"^Perplexity\s*$|{_SEP}Perplexity\s*$"),
        ("Google Docs", rf"{_SEP}Google Docs\s*$"),
        ("Notion", rf"{_SEP}Notion\s*$|^Notion\s*$"),
        ("Linear", rf"{_SEP}Linear\s*$"),
        ("GitHub", rf"{_SEP}GitHub\s*$|^GitHub\s*$"),
    )
)


@dataclass(frozen=True)
class AppContext:
    app: str                 # what macOS calls the app ("Google Chrome")
    site: str = ""           # the site in a browser ("Gmail"), else ""

    @property
    def name(self) -> str:
        """The name the prompts and [apps.tones] see: the site if known."""
        return self.site or self.app

    def describe(self) -> str:
        return f"{self.site} in {self.app}" if self.site else self.app


def is_browser(app: str | None, bundle_id: str | None = None) -> bool:
    if bundle_id and bundle_id in BROWSER_BUNDLES:
        return True
    return (app or "").strip().lower().removesuffix(".app") in BROWSER_NAMES


def page_title(window_title: str | None) -> str:
    """The page's own title: the window title less the browser's suffix."""
    return _BROWSER_SUFFIX.sub("", (window_title or "").strip()).strip()


def site_for(window_title: str | None) -> str:
    """The known site a browser window shows, from its title; "" if none."""
    title = page_title(window_title)
    if not title:
        return ""
    for name, pat in SITES:
        if pat.search(title):
            return name
    return ""


def resolve(app: str | None, bundle_id: str | None = None,
            window_title: str | None = None) -> AppContext | None:
    if not app:
        return None
    site = site_for(window_title) if is_browser(app, bundle_id) else ""
    return AppContext(app=app, site=site)


def window_title(pid: int, timeout_s: float = 0.05) -> str:
    """The title of the app's focused (else main) window over AX; "" when
    unavailable. Never raises; bounded by `timeout_s` per AX call."""
    if pid <= 0:
        return ""
    try:
        from ApplicationServices import (  # type: ignore
            AXUIElementCopyAttributeValue, AXUIElementCreateApplication)
        try:
            from ApplicationServices import AXUIElementSetMessagingTimeout  # type: ignore
        except ImportError:
            AXUIElementSetMessagingTimeout = None
        app = AXUIElementCreateApplication(pid)
        if AXUIElementSetMessagingTimeout is not None:
            AXUIElementSetMessagingTimeout(app, timeout_s)
        for attr in ("AXFocusedWindow", "AXMainWindow"):
            err, win = AXUIElementCopyAttributeValue(app, attr, None)
            if err == 0 and win is not None:
                err, title = AXUIElementCopyAttributeValue(win, "AXTitle", None)
                if err == 0 and title:
                    return str(title)
    except Exception:
        pass
    return ""
