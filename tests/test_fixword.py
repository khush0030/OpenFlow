"""The "fix that" shortcut: fixword.py and ui/fix_box.py."""
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fixword as fw
from autolearn import AutoLearner, read_suggestions
from dictionary import Dictionary


@pytest.fixture
def learner(tmp_path):
    return AutoLearner(tmp_path / "s.json", tmp_path / "d.json")


def d(learner):
    return Dictionary.load_from(learner.dictionary_path)


@pytest.mark.parametrize("raw, want", [
    ("Versel", "Versel"), (" all tough lock. ", "all tough lock"), ("", ""),
    ("a whole line that an editor copied by itself", ""), ("one\ntwo", ""), ("x" * 60, "")])
def test_clean_selection(raw, want):
    assert fw.clean_selection(raw) == want


@pytest.mark.parametrize("heard, term, how", [
    ("hixfield", "Higgsfield", fw.EVERYWHERE),
    ("all tough lock", "Oltaflock", fw.EVERYWHERE),
    ("bath", "Barth", fw.BY_CONTEXT),
    ("will", "Vill", fw.NAME_ONLY),
    ("in the", "Indie", fw.NAME_ONLY),
    ("vercel", "Vercel", fw.NAME_ONLY),
    ("", "Vercel", fw.NAME_ONLY),
    ("their", "there", fw.NOT_A_NAME),
    ("x", "42", fw.NOT_A_NAME)])
def test_plan(heard, term, how):
    assert fw.plan(Dictionary(), heard, term) == how


def test_one_fix_is_enough(learner):
    assert fw.teach(learner, "hixfield", "Higgsfield") == fw.EVERYWHERE
    assert d(learner).correct("Open hixfield now") == "Open Higgsfield now"


def test_an_ordinary_word_is_not_rewritten_everywhere(learner):
    fw.teach(learner, "bath", "Barth")
    fw.teach(learner, "Bark", "Barth")
    fw.teach(learner, "bark", "Barth")
    dic = d(learner)
    assert dic.terms[0].context == "sounds like: Bath, Bark"
    assert dic.correct("The path to the park is long") == "The path to the park is long"
    assert dic.correct("Send it to Bath today") == "Send it to Barth today"


def test_an_ordinary_correction_is_not_learned(learner):
    assert fw.teach(learner, "their", "there") == fw.NOT_A_NAME
    assert not learner.dictionary_path.exists()


def test_a_name_of_yours_is_never_turned_into_another(learner):
    fw.teach(learner, "", "Tamsil")
    assert fw.teach(learner, "Tamsil", "Tamsin") == fw.NAME_ONLY
    assert d(learner).correct("Ask Tamsil about it") == "Ask Tamsil about it"


def test_a_misheard_word_moves_to_the_new_name(learner):
    fw.teach(learner, "zorvek", "Zorvick")
    fw.teach(learner, "zorvek", "Sorvec")
    assert d(learner).correct("Ask zorvek") == "Ask Sorvec"


def test_spelling_of_a_known_name(learner):
    fw.teach(learner, "", "vercel")
    fw.teach(learner, "vercel", "Vercel")
    fw.teach(learner, "", "vercel")
    assert [t.canonical for t in d(learner).terms] == ["Vercel"]


def test_the_user_overrules_a_dismissed_suggestion(learner):
    learner.observe("hixfield", "Higgsfield")
    learner.dismiss("Higgsfield")
    fw.teach(learner, "hixfield", "Higgsfield")
    assert d(learner).terms and read_suggestions(learner.suggestions_path) == []


class Server:
    def __init__(self):
        self.connected, self.sent = False, []

    def send(self, m):
        self.sent.append(m)
        return True


@pytest.fixture
def fix(learner):
    calls = {"spawn": 0, "put": [], "restored": 0, "sel": "hixfield", "editable": True,
             "busy": False}
    f = fw.FixWord(
        learner, spawn=lambda: calls.update(spawn=calls["spawn"] + 1), capture=lambda: "app",
        copy_selection=lambda t: calls["sel"], can_replace=lambda t: calls["editable"],
        put=lambda s, t: calls["put"].append((s, t)) or "pasted",
        restore_clipboard=lambda: calls.update(restored=calls["restored"] + 1),
        busy=lambda: calls["busy"])
    f.server = Server()
    return f, calls


def answer(f, heard, term):
    f.on_message({"type": "fix", "heard": heard, "term": term})
    for _ in range(100):
        import threading
        if not any(t.name == "fix-word" for t in threading.enumerate()):
            return
        time.sleep(0.02)


def test_select_press_type_enter(fix, learner, monkeypatch):
    monkeypatch.setattr(fw, "CLIPBOARD_BACK_S", 0)
    f, calls = fix
    f.press()
    f.press()                                   # still opening: one box
    assert calls["spawn"] == 1
    f.on_connect()
    assert f.server.sent[-1] == {"type": "show", "heard": "hixfield"}
    answer(f, "hixfield", " Higgsfield ")
    assert f.server.sent[-1] == {"type": "close"}
    assert calls["put"] == [("Higgsfield", "app")] and calls["restored"] == 1
    assert d(learner).correct("hixfield") == "Higgsfield"


def test_no_selection_learns_without_pasting(fix, learner):
    f, calls = fix
    calls["sel"] = ""
    f.press()
    f.on_connect()
    answer(f, "hixfield", "Higgsfield")
    assert calls["put"] == [] and d(learner).terms


def test_a_word_in_a_page_is_learned_but_not_pasted(fix, learner):
    f, calls = fix
    calls["editable"] = False
    f.press()
    answer(f, "hixfield", "Higgsfield")
    assert calls["put"] == [] and d(learner).terms


def test_escape_and_recording_do_nothing(fix, learner):
    f, calls = fix
    f.press()
    f.on_connect()
    f.on_gone()
    answer(f, "hixfield", "Higgsfield")         # too late
    assert calls["put"] == [] and not learner.dictionary_path.exists()
    calls["busy"] = True
    f.press()
    assert calls["spawn"] == 1


def test_the_words_stay_out_of_the_log(fix, capsys, monkeypatch):
    monkeypatch.setattr(fw, "CLIPBOARD_BACK_S", 0)
    f, _ = fix
    f.press()
    answer(f, "hixfield", "Higgsfield")
    out = capsys.readouterr().out
    assert "[fixword]" in out and "iggsfield" not in out and "hixfield" not in out


# -- the box, over a real socket ------------------------------------------------

@pytest.fixture
def link(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    import tempfile
    from ui import fix_box
    from widget_channel import WidgetServer
    app = QApplication.instance() or QApplication([])
    path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "f.sock")   # AF_UNIX paths are short
    got, quits = [], []
    server = WidgetServer(path, on_message=got.append,
                          on_connect=lambda: server.send({"type": "show", "heard": "hixfield"}))
    server.start()
    ln = fix_box.FixLink(path, quit=lambda: quits.append(1), activate=lambda: None)

    def until(cond):
        end = time.monotonic() + 3
        while not cond() and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)
        assert cond()
    assert ln.open()
    until(lambda: ln.box is not None)
    yield ln, server, got, quits, until
    ln.finish()
    server.stop()


def test_box_sends_the_fix_and_closes(link):
    ln, server, got, quits, until = link
    assert ln.box.heard.text() == "hixfield"
    ln.box.save()
    assert got == [] and quits == []            # nothing typed yet
    ln.box.term.setText("Higgsfield")
    ln.box.term.returnPressed.emit()
    until(lambda: got)
    assert got == [{"type": "fix", "heard": "hixfield", "term": "Higgsfield"}]
    server.send({"type": "close"})
    until(lambda: quits)


def test_escape_hangs_up_without_a_fix(link):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    ln, server, got, quits, until = link
    QTest.keyClick(ln.box, Qt.Key.Key_Escape)
    until(lambda: quits and not server.connected)
    assert got == []
