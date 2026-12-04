"""Tools › Check fonts…"""
from collections import Counter

from lokingual.core import fonts
from lokingual.gui.font_dialog import FontDialog, suggestion_chars


class FakeWs:
    name = "Game"

    def __init__(self, tmp_path):
        self.plugin = type("P", (), {"font_replacement": True, "font_check": True})()
        self.font = ""
        self.tmp = tmp_path

    def translated_chars(self):
        return Counter({"a": 5, "ß": 2, "♥": 1})

    def font_report(self, needed):
        reps = [fonts.FontReport("game/gui/a.ttf", {"ß": 2})]
        if self.font:
            reps.insert(0, fonts.FontReport(f"Replacement: {self.font}"))
        return reps

    def replacement_font(self):
        return self.font

    def set_replacement_font(self, path):
        self.font = path or ""


def test_dialog_check_and_replacement(qtbot, tmp_path, monkeypatch):
    from fontutil import ttf
    ws = FakeWs(tmp_path)
    d = FontDialog(ws)
    qtbot.addWidget(d)
    qtbot.waitUntil(lambda: d._job is None and d.table.rowCount() == 1, timeout=5000)
    assert "1 font(s) lack" in d.status.text() and "ß" in d.table.item(0, 1).text()
    good = tmp_path / "Good.ttf"
    good.write_bytes(ttf("aß"))
    monkeypatch.setattr(fonts, "suggest_fonts", lambda want, should_stop=None: [str(good)])
    d.find_installed()
    qtbot.waitUntil(lambda: d._job is None and d.suggestions.count() == 1, timeout=5000)
    d._use_selected()
    qtbot.waitUntil(lambda: d._job is None and d.table.rowCount() == 2, timeout=5000)
    assert ws.font == str(good) and str(good) in d.font_label.text()
    d.set_font("")
    assert ws.font == "" and "None" in d.font_label.text()
    assert suggestion_chars({"a", "ß", "♥", "!"}) == {"a", "ß", "!"}
