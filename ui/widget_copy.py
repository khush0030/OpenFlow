"""Every user-facing string on the flow widget (spec §4–5)."""
from __future__ import annotations

DICTATE = "Dictate"
HANDS_FREE = "Hands-free"
CANT_HEAR = "Can't hear you"
MIC_SETTINGS = "Mic settings"
# macOS audio stalled (often a monitor's HDMI audio failing to start).
MIC_BUSY = "Mic busy · try again"
CANCELLED = "Transcript cancelled"
UNDO = "Undo"
ERROR = "Couldn't transcribe"
WRITE_ERROR = "Couldn't write that"   # edit / command: the LLM call failed
RETRY = "Retry"
# Transcription failed but the take's audio is saved (Phase 4).
SAVED = "Saved"
OFFLINE_SAVED = "Offline · saved"
# The daemon dropped or stopped answering; the widget brings it back
# (supervisor.Restarter) and says so quietly.
RESTARTING = "Restarting…"
STOPPED = "OpenFlow stopped"
RESTART = "Restart"
CARD_HEADING = "No text box selected"
CARD_HINT = "Click any text box to paste"
# Card after a paste that couldn't land (state 6, reason "not_pasted").
CARD_NOT_PASTED_HEADING = "Couldn't paste"
CARD_NOT_PASTED_HINT = "On your clipboard · ⌘V to paste"
# Card for an earlier take that lost the widget to a newer one (reason "queued").
CARD_QUEUED_HEADING = "Earlier dictation"
CARD_QUEUED_HINT = "Not pasted · Copy to use it"
# Card for a saved take that transcribed itself once back online (reason
# "recovered"); its text is already on the clipboard.
CARD_RECOVERED_HEADING = "Recovered dictation"
CARD_RECOVERED_HINT = "On your clipboard · ⌘V to paste"
COPY = "Copy"
MENU_APPEARANCE = "Appearance"
MENU_HIDE = "Hide for 1 hour"
MENU_SETTINGS = "Settings"
MENU_MIC = "Microphone"
MENU_MIC_DEFAULT = "System default"
MENU_TONE = "Tone"
MENU_HISTORY = "Transcript history"
MENU_PASTE_LAST = "Paste last transcript"
TONE_LABELS = {"raw": "Raw", "verbatim": "Verbatim", "smart": "Smart", "casual": "Casual",
               "professional": "Professional", "email": "Email", "slack": "Slack",
               "bullets": "Bullet points"}
MENU_POSITION = "Position"

APPEARANCE_LABELS = {"paper": "Paper", "ink": "Ink", "auto": "Match system"}
POSITION_LABELS = {"left": "Left edge", "bottom": "Bottom centre", "right": "Right edge"}

_KEY_NAMES = {
    "cmd_r": "⌘ right", "cmd_l": "⌘ left", "cmd": "⌘",
    "alt_r": "⌥ right", "alt_l": "⌥ left", "alt": "⌥",
    "ctrl_r": "⌃ right", "ctrl_l": "⌃ left", "ctrl": "⌃",
    "shift_r": "⇧ right", "shift_l": "⇧ left",
    "fn": "fn", "caps_lock": "⇪",
}


def key_name(key: str) -> str:
    """Display name for a configured key, e.g. '⌘ right', 'F5'."""
    k = (key or "").strip().lower()
    name = _KEY_NAMES.get(k)
    if name is None:
        name = k.upper() if k.startswith("f") and k[1:].isdigit() else k
    return name


def hold_label(key: str) -> str:
    """Tooltip hint for the configured hold-to-talk key, e.g. 'Hold ⌘ right'."""
    return f"Hold {key_name(key)}"


def finish_label(key: str) -> str:
    """Hands-free hint after HANDS_FREE, e.g. '· tap ⌘ right to finish'."""
    return f"· tap {key_name(key)} to finish"
