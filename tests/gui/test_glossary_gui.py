"""Glossary editor, the review's "Glossary" filter and the glossary line in translation runs."""
import pytest
from PySide6.QtCore import Qt

from lokingual.core import glossary as g
from lokingual.core.llm import OpenAICompatible, Usage
from lokingual.gui.glossary_dialog import COL_GENDER, COL_KEEP, COL_TRANSLATION, GlossaryDialog
from lokingual.gui.review_window import GLOSSARY, ReviewWindow


@pytest.fixture
def payloads(monkeypatch):
    seen = []

    def chat(self, model, system, user):
        seen.append(user)
        lines = [l.split("\t") for l in user.splitlines() if not l.startswith("#")]
        return "\n".join(f"{i}\tDE {t}" for i, *_, t in lines), Usage(10, 12)
    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    return seen


def test_dialog_roundtrip(qtbot, workspace, monkeypatch):
    d = GlossaryDialog(workspace, None, new_term="alpha")
    qtbot.addWidget(d)
    t = d.tables["game"]
    assert t.rowCount() == 1 and t.item(0, 0).text() == "alpha"
    t.item(0, COL_TRANSLATION).setText("Alpha-DE")
    d.tabs.setCurrentIndex(1)
    row = d.current_table().add_term(g.Term("Kai"))
    d.current_table().item(row, COL_KEEP).setCheckState(Qt.CheckState.Checked)
    combo = d.current_table().cellWidget(row, COL_GENDER)
    combo.setCurrentIndex(combo.findData("m"))
    d.save()
    assert d.result() == d.DialogCode.Accepted
    game_path, shared_path = workspace.glossary_paths()
    assert [x.to_dict() for x in g.load_terms(game_path)] == [{"term": "alpha", "translation": "Alpha-DE"}]
    assert [x.to_dict() for x in g.load_terms(shared_path)] == [{"term": "Kai", "keep": True, "gender": "m"}]
    d2 = GlossaryDialog(workspace, None, new_term="ALPHA")      # existing term is selected, not added
    qtbot.addWidget(d2)
    assert d2.tables["game"].rowCount() == 1 and d2.tables["shared"].rowCount() == 1


def test_duplicates_not_saved(qtbot, workspace, monkeypatch):
    warned = []
    monkeypatch.setattr("lokingual.gui.glossary_dialog.QMessageBox.warning", lambda *a: warned.append(a[2]))
    d = GlossaryDialog(workspace, None)
    qtbot.addWidget(d)
    d.tables["game"].add_term(g.Term("Moon", "Mond"))
    d.tables["game"].add_term(g.Term("moon", "Luna"))
    d.save()
    assert warned and "moon" in warned[0].lower() and d.result() != d.DialogCode.Accepted
    assert g.load_terms(workspace.glossary_paths()[0]) == []


def test_damaged_file_is_left_alone(qtbot, workspace):
    path = workspace.glossary_paths()[0]
    import os
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write("{broken")
    d = GlossaryDialog(workspace, None)
    qtbot.addWidget(d)
    assert not d.tables["game"].isEnabled()
    d.save()
    assert open(path).read() == "{broken"


def test_run_sends_glossary_and_review_filter(qtbot, workspace, payloads, monkeypatch):
    g.save_terms(workspace.glossary_paths()[0], [g.Term("alpha", "Alfa")])
    workspace.translate(["fake-model"], log=lambda *_: None)
    assert any(p.startswith(g.GLOSSARY_HEAD + "alpha => Alfa") for p in payloads)
    assert not any(g.GLOSSARY_HEAD in p for p in payloads if "alpha" not in p.lower())
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    w.status_combo.setCurrentIndex(w.status_combo.findData(GLOSSARY))
    shown = [w.model.row_dict(w._source_of(i)) for i in range(w.proxy.rowCount())]
    # "DE …" answers keep "alpha" but never use "Alfa"
    assert shown and all("alpha" in r["source"].lower() for r in shown)
    w.select_proxy_row(0)
    assert "alpha → Alfa" in w.reason_label.text()
    g.save_terms(workspace.glossary_paths()[0], [])
    w.glossary_changed()
    assert w.proxy.rowCount() == 0


def test_find_characters_and_suggest_genders(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(type(workspace), "speakers", lambda self: [("Mia", 9), ("Kai", 4), ("Ann", 1)])
    calls = []

    def suggest(self, names, provider=None, log=lambda _: None, should_stop=lambda: False):
        calls.append(list(names))
        return {"Mia": ("f", "called sister"), "Kai": ("m", "he")}
    monkeypatch.setattr(type(workspace), "suggest_genders", suggest)
    monkeypatch.setattr(type(workspace), "provider_info", lambda self, n=None: type("P", (), {"name": "fake"})())
    infos = []
    monkeypatch.setattr("lokingual.gui.glossary_dialog.QMessageBox.information", lambda *a: infos.append(a[2]))
    d = GlossaryDialog(workspace, None)
    qtbot.addWidget(d)
    d.tables["shared"].add_term(g.Term("Ann", gender="f"))
    picked = []
    d._pick_speakers = lambda choices: picked.extend(choices) or [n for n, _, known in choices if not known]
    d.find_characters()
    assert picked == [("Mia", 9, False), ("Kai", 4, False), ("Ann", 1, True)]
    t = d.tables["game"]
    assert [t.item(r, 0).text() for r in range(t.rowCount())] == ["Mia", "Kai"]
    d._confirm_suggest = lambda n, p: True
    d.suggest_genders()
    qtbot.waitUntil(lambda: d._job is None, timeout=5000)
    assert calls == [["Mia", "Kai"]]
    assert [t.gender_combo(r).currentData() for r in range(2)] == ["f", "m"]
    assert "called sister" in t.gender_combo(0).toolTip()
    d.save()
    saved = {x.term: x for x in g.load_terms(workspace.glossary_paths()[0])}
    assert saved["Mia"].gender == "f" and saved["Mia"].speaker and not saved["Mia"].keep
