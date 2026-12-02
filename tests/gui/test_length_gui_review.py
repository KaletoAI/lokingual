"""GUI tests for character counts, tiered limits, Too long filter, source-length filter and manual limits in Review."""
from __future__ import annotations

import os

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QFormLayout, QMessageBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import lokingual.gui.main_window as mw
from lokingual.core.length import DEFAULT_TIERS, limit_for, limit_from_count, tiers_to_config
from lokingual.core.memory import FAILED, REFUSED, STALE, TRANSLATED, TranslationMemory
from lokingual.gui.review_window import (
    ALL,
    COL_DST_CHARS,
    COL_MODEL,
    COL_PACKAGES,
    COL_SOURCE,
    COL_SRC_CHARS,
    COL_STATUS,
    COL_TRANSLATION,
    COLUMNS,
    SCOPE_BOTH,
    SCOPE_SOURCE,
    SCOPE_TRANSLATION,
    SEARCH_SCOPE_KEY,
    TOO_LONG,
    ReviewFilter,
    ReviewModel,
    ReviewWindow,
)
from lokingual.gui.theme import DARK, LIGHT, apply_theme
from lokingual.gui.translate_dialog import TranslateDialog

from .conftest_extra import providers  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def isolated_qsettings(tmp_path, monkeypatch):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))
    return path


@pytest.fixture
def no_boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(
            QMessageBox,
            name,
            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No,
        )
    return shown


@pytest.fixture
def window(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    monkeypatch.setattr(ReviewWindow, "_confirm_reset", lambda self: True)
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    return w


def _visible_sources(w: ReviewWindow) -> list[str]:
    return [w.proxy.index(i, COL_SOURCE).data(Qt.ItemDataRole.ToolTipRole) for i in range(w.proxy.rowCount())]


def _select_source(w: ReviewWindow, source: str) -> None:
    for i in range(w.model.rowCount()):
        if w.model.row_dict(i)["source"] == source:
            assert w.select_source_row(i)
            return
    raise AssertionError(source)


def _form_labels(form: QFormLayout) -> list[str]:
    out = []
    for r in range(form.rowCount()):
        item = form.itemAt(r, QFormLayout.ItemRole.LabelRole)
        if item is not None and item.widget() is not None:
            out.append(item.widget().text())
    return out


# ---------------------------------------------------------------- columns & numeric sort
def test_columns_headers_alignment_and_numeric_sort(qtbot, workspace, monkeypatch):
    assert COLUMNS == ("Status", "Source", "Translation", "Src chars", "Tr chars", "Model", "Packages")
    assert (COL_STATUS, COL_SOURCE, COL_TRANSLATION, COL_SRC_CHARS, COL_DST_CHARS, COL_MODEL, COL_PACKAGES) == (
        0, 1, 2, 3, 4, 5, 6,
    )

    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)

    assert w.model.headerData(COL_SRC_CHARS, Qt.Orientation.Horizontal, Qt.ItemDataRole.ToolTipRole) == (
        "Characters of the source text"
    )
    assert w.model.headerData(COL_DST_CHARS, Qt.Orientation.Horizontal, Qt.ItemDataRole.ToolTipRole) == (
        "Characters of the translation (red: longer than its limit)"
    )
    assert w.table.columnWidth(COL_SRC_CHARS) == 70
    assert w.table.columnWidth(COL_DST_CHARS) == 70

    right_vcenter = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    assert w.model.index(0, COL_SRC_CHARS).data(Qt.ItemDataRole.TextAlignmentRole) == right_vcenter
    assert w.model.index(0, COL_DST_CHARS).data(Qt.ItemDataRole.TextAlignmentRole) == right_vcenter

    # Synthetic rows with multi-digit counts (5, 12, 100) + open row without translation
    rows = [
        {"source": "a" * 100, "src_chars": 100, "translation": "t" * 12, "dst_chars": 12,
         "max_chars": None, "status": "translated", "model": "m", "packages": ["A"]},
        {"source": "b" * 5, "src_chars": 5, "translation": "", "dst_chars": 0,
         "max_chars": None, "status": "open", "model": "", "packages": ["A"]},
        {"source": "c" * 12, "src_chars": 12, "translation": "u" * 100, "dst_chars": 100,
         "max_chars": None, "status": "translated", "model": "m", "packages": ["A"]},
        {"source": "d" * 20, "src_chars": 20, "translation": "v" * 5, "dst_chars": 5,
         "max_chars": None, "status": "reviewed", "model": "human", "packages": ["A"]},
    ]
    w.model.set_rows(rows)

    # DisplayRole returns int for Src chars, int for translated Tr chars, None for untranslated
    assert w.model.index(0, COL_SRC_CHARS).data() == 100
    assert type(w.model.index(0, COL_SRC_CHARS).data()) is int
    assert w.model.index(0, COL_DST_CHARS).data() == 12
    assert type(w.model.index(0, COL_DST_CHARS).data()) is int
    assert w.model.index(1, COL_DST_CHARS).data() is None

    # Numeric sort on Src chars (5 < 12 < 20 < 100, not lexicographic "100" < "12" < "20" < "5")
    w.table.sortByColumn(COL_SRC_CHARS, Qt.SortOrder.AscendingOrder)
    assert [w.proxy.index(i, COL_SRC_CHARS).data() for i in range(4)] == [5, 12, 20, 100]
    w.table.sortByColumn(COL_SRC_CHARS, Qt.SortOrder.DescendingOrder)
    assert [w.proxy.index(i, COL_SRC_CHARS).data() for i in range(4)] == [100, 20, 12, 5]

    # Numeric sort on Tr chars (untranslated None sorts as 0: first in ascending, last in descending)
    w.table.sortByColumn(COL_DST_CHARS, Qt.SortOrder.AscendingOrder)
    assert [w.proxy.index(i, COL_DST_CHARS).data() for i in range(4)] == [None, 5, 12, 100]
    w.table.sortByColumn(COL_DST_CHARS, Qt.SortOrder.DescendingOrder)
    assert [w.proxy.index(i, COL_DST_CHARS).data() for i in range(4)] == [100, 12, 5, None]


# ---------------------------------------------------------------- row_limit parity, colour & tooltip
def test_row_limit_parity_0_to_300_and_cell_colour_tooltip(qapp, qtbot, workspace, monkeypatch):
    # Exact parity between ReviewModel.row_limit and core limit_for for lengths 0..300
    range_rows = [{"source": "a" * n, "src_chars": n, "translation": "t", "dst_chars": 1,
                   "max_chars": None, "status": "translated", "model": "m", "packages": ["P"]}
                  for n in range(301)]
    rm = ReviewModel(range_rows)
    for tiers in (
        DEFAULT_TIERS,
        ((5, 20, 4), (20, 30, 3), (80, 35, 6), (None, 45, 3)),
        ((None, 0, 0),),
    ):
        rm.set_length_rule(True, tiers)
        for n in range(301):
            expected = limit_for("a" * n, tiers)
            assert rm.row_limit(n) == expected == limit_from_count(n, tiers)

    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    mem = workspace.memory
    # "happy alpha" = 11 chars (<= 20) -> +30 %, min +3 -> 15
    # "happy beta"  = 10 chars (<= 20) -> +30 %, min +3 -> 13
    # "Hello {0} from beta" = 19 chars (<= 20) -> +30 %, min +3 -> 25
    # "I feel good about beta." = 23 chars (> 20) -> +40 %, min +3 -> 33
    mem.set("happy alpha", "x" * 16, TRANSLATED, "m", "p")           # 16 > 15: too long
    mem.set("happy beta", "y" * 13, TRANSLATED, "m", "p")            # 13 <= 13: fits
    mem.set("I feel good about alpha.", "z" * 14, TRANSLATED, "m", "p")
    mem.set_max_chars("I feel good about alpha.", 12)                # 14 > 12 (manual): too long
    mem.set("I feel good about beta.", "w" * 33, TRANSLATED, "m", "p")  # 33 <= 33: fits
    mem.save()

    apply_theme(qapp, "light")
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)

    # Compare model.row_limit with Workspace.effective_limit across tier configs
    for enabled, tiers in (
        (True, DEFAULT_TIERS),
        (True, ((12, 0, 0), (None, 75, 5))),
        (False, DEFAULT_TIERS),
    ):
        workspace.cfg["length_limit"] = enabled
        workspace.cfg["length_tiers"] = tiers_to_config(tiers)
        w.model.set_length_rule(*workspace.length_settings())
        for i in range(w.model.rowCount()):
            r = w.model.row_dict(i)
            src = r["source"]
            assert w.model.row_limit(r) == workspace.effective_limit(src, mem.get(src))
            assert w.model.row_limit(i) == w.model.row_limit(r)

    # Restore default
    workspace.cfg["length_limit"] = True
    workspace.cfg["length_tiers"] = tiers_to_config(DEFAULT_TIERS)
    w.model.set_length_rule(True, DEFAULT_TIERS)

    by_src = {w.model.row_dict(i)["source"]: i for i in range(w.model.rowCount())}
    idx_long = w.model.index(by_src["happy alpha"], COL_DST_CHARS)
    idx_ok = w.model.index(by_src["happy beta"], COL_DST_CHARS)
    idx_manual = w.model.index(by_src["I feel good about alpha."], COL_DST_CHARS)
    idx_longer_tier = w.model.index(by_src["I feel good about beta."], COL_DST_CHARS)
    idx_open = w.model.index(by_src["Hello {0} from beta"], COL_DST_CHARS)

    assert w.model.too_long(by_src["happy alpha"]) is True
    assert w.model.too_long(by_src["happy beta"]) is False
    assert w.model.too_long(by_src["I feel good about alpha."]) is True
    assert w.model.too_long(by_src["I feel good about beta."]) is False
    assert w.model.too_long(by_src["Hello {0} from beta"]) is False

    # ForegroundRole follows active theme error token
    assert idx_long.data(Qt.ItemDataRole.ForegroundRole).color().name() == LIGHT.error
    assert idx_manual.data(Qt.ItemDataRole.ForegroundRole).color().name() == LIGHT.error
    assert idx_ok.data(Qt.ItemDataRole.ForegroundRole) is None
    assert idx_open.data(Qt.ItemDataRole.ForegroundRole) is None

    apply_theme(qapp, "dark")
    assert idx_long.data(Qt.ItemDataRole.ForegroundRole).color().name() == DARK.error

    # ToolTipRole explains matched tier rule vs manual limit
    assert idx_long.data(Qt.ItemDataRole.ToolTipRole) == "16 of max 15 characters (≤ 20 chars: +30 % (min +3))"
    assert idx_ok.data(Qt.ItemDataRole.ToolTipRole) == "13 of max 13 characters (≤ 20 chars: +30 % (min +3))"
    assert idx_longer_tier.data(Qt.ItemDataRole.ToolTipRole) == "33 of max 33 characters (longer: +40 % (min +3))"
    assert idx_manual.data(Qt.ItemDataRole.ToolTipRole) == "14 of max 12 characters (manual limit)"
    assert idx_open.data(Qt.ItemDataRole.ToolTipRole) is None
    apply_theme(qapp, "system")


# ---------------------------------------------------------------- Too long status filter
def test_too_long_status_filter_and_save_manual_edit(window, workspace):
    mem = workspace.memory
    mem.set("happy alpha", "x" * 20, TRANSLATED, "m")                # 20 > 15: too long
    mem.set("happy beta", "y" * 10, TRANSLATED, "m")                 # 10 <= 13: ok
    mem.set("I feel good about alpha.", "z" * 90, FAILED, "m")       # failed (no translation, only last_output)
    mem.set("I feel good about beta.", "I'm sorry " * 10, REFUSED, "m")
    e_stale = mem.entries.setdefault("stale_chk", {"src": "Hello {0} from alpha", "status": STALE, "suggestion": "s" * 90})
    mem._count(e_stale)
    mem.save()
    window.reload_from_memory()

    # Check combo item position and tooltip
    assert window.status_combo.itemText(1) == "Failed + refused"
    assert window.status_combo.itemText(2) == "Too long"
    assert window.status_combo.itemData(2) == TOO_LONG
    assert window.status_combo.itemData(2, Qt.ItemDataRole.ToolTipRole) == (
        "Translations longer than their character limit"
    )

    window.status_combo.setCurrentIndex(window.status_combo.findData(TOO_LONG))
    assert _visible_sources(window) == ["happy alpha"]

    # Shortening and saving updates dst_chars, Tr chars cell and removes row from Too long filter
    _select_source(window, "happy alpha")
    window.translation_edit.setPlainText("kurz")
    assert window.save_current()
    row = window.current_row()
    assert row["dst_chars"] == 4 and not window.model.too_long(row)
    assert window.proxy.rowCount() == 0

    # Saving an over-limit manual edit marks the row too long and includes it in Too long filter
    window.status_combo.setCurrentIndex(window.status_combo.findData(ALL))
    _select_source(window, "happy beta")
    window.translation_edit.setPlainText("viel zu langer manueller Text")
    assert window.save_current()
    window.status_combo.setCurrentIndex(window.status_combo.findData(TOO_LONG))
    assert _visible_sources(window) == ["happy beta"]


# ---------------------------------------------------------------- source-length filter + search
def test_review_source_length_filter_and_combination_with_search(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    workspace.memory.set("happy alpha", "sonnig kurz", TRANSLATED, "m")
    workspace.memory.set("I feel good about beta.", "sonnig lang", TRANSLATED, "m")
    workspace.memory.save()

    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)

    for spin in (w.src_min_spin, w.src_max_spin):
        assert spin.minimum() == 0
        assert spin.specialValueText() == "any"
        assert spin.suffix() == " chars"
        assert spin.value() == 0
    assert w.proxy.rowCount() == 8

    # Fast path stays untouched when length filter is inactive (0, 0)
    assert w.model._haystack is None
    w.search_edit.setText("sonnig")
    assert w.model._haystack is not None
    assert set(_visible_sources(w)) == {"happy alpha", "I feel good about beta."}
    w.search_edit.clear()

    # Upper bound only: <= 11 chars -> "happy alpha" (11) and "happy beta" (10)
    w.src_max_spin.setValue(11)
    assert set(_visible_sources(w)) == {"happy alpha", "happy beta"}

    # Combined with search: "sonnig" AND <= 11 chars -> only "happy alpha"
    w.search_edit.setText("sonnig")
    assert _visible_sources(w) == ["happy alpha"]

    # Range 20..24 chars + search cleared -> "Hello {0} from alpha" (20),
    # "I feel good about beta." (23), "I feel good about alpha." (24)
    w.search_edit.clear()
    w.src_min_spin.setValue(20)
    w.src_max_spin.setValue(24)
    assert set(_visible_sources(w)) == {
        "Hello {0} from alpha",
        "I feel good about beta.",
        "I feel good about alpha.",
    }

    # Range 20..24 chars combined with search "sonnig" -> only "I feel good about beta."
    w.search_edit.setText("sonnig")
    assert _visible_sources(w) == ["I feel good about beta."]

    # Clearing both spinboxes back to 0 ("any") restores search-only match set
    w.src_min_spin.setValue(0)
    w.src_max_spin.setValue(0)
    assert set(_visible_sources(w)) == {"happy alpha", "I feel good about beta."}


# ---------------------------------------------------------------- search scope & QSettings
def test_search_scope_fast_and_filtered_paths_caches_and_qsettings(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    workspace.memory.set("happy alpha", "sonnig eins", TRANSLATED, "m")
    workspace.memory.set("happy beta", "alpha welle", TRANSLATED, "m")
    workspace.memory.save()

    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)

    items = [(w.scope_combo.itemText(i), w.scope_combo.itemData(i)) for i in range(w.scope_combo.count())]
    assert items == [
        ("Source + translation", SCOPE_BOTH),
        ("Source", SCOPE_SOURCE),
        ("Translation", SCOPE_TRANSLATION),
    ]
    assert w.scope_combo.currentData() == SCOPE_BOTH
    assert w.scope_combo.toolTip()
    assert w.search_edit.placeholderText() == "Search source and translation…"

    # Lazy caches start as None before searching
    assert w.model._haystack is None
    assert w.model._src_haystack is None
    assert w.model._dst_haystack is None

    # Fast path (status=All, no package/model/length filter): "alpha" is in 4 sources AND in "happy beta"'s translation
    w.search_edit.setText("alpha")
    assert w.model._haystack is not None and w.model._src_haystack is None and w.model._dst_haystack is None
    assert set(_visible_sources(w)) == {
        "happy alpha",
        "I feel good about alpha.",
        "[INITIATOR_nameDef] waved at alpha.",
        "Hello {0} from alpha",
        "happy beta",
    }

    # Source only
    w.scope_combo.setCurrentIndex(w.scope_combo.findData(SCOPE_SOURCE))
    assert w.search_edit.placeholderText() == "Search source…"
    assert "Ctrl+F" in w.search_edit.toolTip()
    assert w.model._src_haystack is not None and w.model._dst_haystack is None
    assert set(_visible_sources(w)) == {
        "happy alpha",
        "I feel good about alpha.",
        "[INITIATOR_nameDef] waved at alpha.",
        "Hello {0} from alpha",
    }

    # Translation only
    w.scope_combo.setCurrentIndex(w.scope_combo.findData(SCOPE_TRANSLATION))
    assert w.search_edit.placeholderText() == "Search translation…"
    assert "Ctrl+F" in w.search_edit.toolTip()
    assert w.model._dst_haystack is not None
    assert _visible_sources(w) == ["happy beta"]

    # Non-fast path (combined with package filter)
    w.package_combo.setCurrentText("Alpha Mod")
    assert _visible_sources(w) == []
    w.search_edit.setText("sonnig")
    assert _visible_sources(w) == ["happy alpha"]

    # update_row updates all built caches; set_rows invalidates all three
    hb_idx = next(i for i in range(w.model.rowCount()) if w.model.row_dict(i)["source"] == "happy alpha")
    w.model.update_row(hb_idx, translation="regen zwei")
    assert _visible_sources(w) == []
    w.search_edit.setText("regen")
    assert _visible_sources(w) == ["happy alpha"]

    # QSettings persisted review/search_scope = "translation" and restores on new window
    assert mw.qsettings().value(SEARCH_SCOPE_KEY) == SCOPE_TRANSLATION
    w2 = ReviewWindow(workspace, None)
    qtbot.addWidget(w2)
    assert w2.scope_combo.currentData() == SCOPE_TRANSLATION
    assert w2.proxy._scope == SCOPE_TRANSLATION
    assert w2.search_edit.placeholderText() == "Search translation…"
    w2.search_edit.setText("welle")
    assert _visible_sources(w2) == ["happy beta"]

    # set_rows invalidates stale caches (rebuilt on active search, or stays None when search is empty)
    w.model.set_rows(workspace.strings(similar=False))
    assert _visible_sources(w) == []  # old "regen" cache replaced by disk "sonnig eins"
    w.search_edit.clear()
    w.model.set_rows(workspace.strings(similar=False))
    assert w.model._haystack is None and w.model._src_haystack is None and w.model._dst_haystack is None

    filt = ReviewFilter()
    filt.setSourceModel(w.model)
    filt.set_scope(SCOPE_SOURCE)
    filt.set_text("sonnig")
    assert filt.rowCount() == 0
    filt.set_scope(SCOPE_TRANSLATION)
    assert filt.rowCount() == 1


# ---------------------------------------------------------------- editor length line, spinbox & clear limit
def test_editor_length_line_live_update_prefill_and_clear_limit(window, workspace):
    labels = _form_labels(window._editor_form)
    assert labels[:3] == ["Source:", "Translation:", "Length:"]

    # "happy alpha" = 11 chars -> +30 % (min +3) = 15 chars
    _select_source(window, "happy alpha")
    assert window.limit_spin.minimum() == 1 and window.limit_spin.maximum() == 100_000
    assert window.limit_spin.suffix() == " chars"
    assert window.limit_spin.value() == 15
    assert window.clear_limit_btn.isHidden()
    assert window.retranslate_limit_btn.isEnabled()
    assert window.retranslate_limit_btn.toolTip() == (
        "Translate this string again; the model gets this maximum number of characters"
    )
    assert window.length_label.text() == "Source 11 · Translation 0 / max 15"
    assert window.length_label.property("role") == "muted"

    # Live update on typing -> error when > 15, back to muted when <= 15
    window.translation_edit.setPlainText("123456789012345")
    assert window.length_label.text() == "Source 11 · Translation 15 / max 15"
    assert window.length_label.property("role") == "muted"

    window.translation_edit.setPlainText("1234567890123456")
    assert window.length_label.text() == "Source 11 · Translation 16 / max 15"
    assert window.length_label.property("role") == "error"

    window.translation_edit.setPlainText("kurz")
    assert window.length_label.text() == "Source 11 · Translation 4 / max 15"
    assert window.length_label.property("role") == "muted"
    window.translation_edit.setPlainText("")

    # Disabled length limit in settings: length line says "no limit", spinbox prefills DEFAULT_TIERS
    workspace.cfg["length_limit"] = False
    workspace.cfg["length_tiers"] = [{"up_to": None, "percent": 80, "min_extra": 10}]
    window.reload_from_memory()
    _select_source(window, "I feel good about alpha.")  # 24 chars -> DEFAULT_TIERS (+40 %, min +3) = 34
    assert window.length_label.text() == "Source 24 · Translation 0 · no limit"
    assert window.length_label.property("role") == "muted"
    assert window.limit_spin.value() == limit_for("I feel good about alpha.", DEFAULT_TIERS) == 34
    window.translation_edit.setPlainText("x" * 200)
    assert window.length_label.property("role") == "muted"
    window.translation_edit.setPlainText("")

    # Re-enable with custom tiers -> reload_from_memory reacts to changed tiers (11 * 1.5 = 16.5 -> 17)
    workspace.cfg["length_limit"] = True
    workspace.cfg["length_tiers"] = [
        {"up_to": 20, "percent": 50, "min_extra": 3},
        {"up_to": None, "percent": 60, "min_extra": 5},
    ]
    window.reload_from_memory()
    _select_source(window, "happy alpha")
    assert window.limit_spin.value() == 17
    assert window.length_label.text() == "Source 11 · Translation 0 / max 17"

    # Stored manual max_chars: length line shows "(manual)", spinbox prefilled with max_chars, Clear limit visible
    workspace.memory.set("happy alpha", "fröhlich alpha", TRANSLATED, "m")
    workspace.memory.set_max_chars("happy alpha", 12)
    workspace.memory.save()
    window.reload_from_memory()
    _select_source(window, "happy alpha")
    assert window.limit_spin.value() == 12
    assert not window.clear_limit_btn.isHidden() and window.clear_limit_btn.isEnabled()
    assert window.length_label.text() == "Source 11 · Translation 14 / max 12 (manual)"
    assert window.length_label.property("role") == "error"

    # Clear limit removes max_chars, saves memory, falls back to custom tier (+50 % = 17)
    window.clear_limit_btn.click()
    assert window.clear_limit_btn.isHidden()
    assert window.limit_spin.value() == 17
    assert window.length_label.text() == "Source 11 · Translation 14 / max 17"
    assert window.length_label.property("role") == "muted"
    assert "max_chars" not in TranslationMemory(workspace.memory.path, "de").get("happy alpha")

    # reload_from_memory re-filters TOO_LONG when tiers tighten
    window.status_combo.setCurrentIndex(window.status_combo.findData(TOO_LONG))
    assert _visible_sources(window) == []
    workspace.cfg["length_tiers"] = [{"up_to": None, "percent": 0, "min_extra": 0}]
    window.reload_from_memory()
    assert _visible_sources(window) == ["happy alpha"]
    window.status_combo.setCurrentIndex(window.status_combo.findData(ALL))

    # Controls disabled when no row is shown
    window.search_edit.setText("no_matching_row_anywhere")
    assert window.current_row() is None
    assert not window.limit_spin.isEnabled()
    assert not window.retranslate_limit_btn.isEnabled()
    assert window.clear_limit_btn.isHidden()
    assert window.length_label.text() == "–"


# ---------------------------------------------------------------- signal & MainWindow integration
def test_retranslate_limited_signal_and_unsaved_handling(window):
    emitted = []
    window.retranslate_limited.connect(lambda src, lim: emitted.append((src, lim)))

    _select_source(window, "happy alpha")
    window.limit_spin.setValue(22)

    # Unsaved edit + cancel blocks emission
    window._ask_unsaved = lambda: "cancel"
    window.translation_edit.setPlainText("unsaved")
    window.retranslate_limit_btn.click()
    assert emitted == []

    # Unsaved edit + save preserves spinbox value (22) and emits
    window._ask_unsaved = lambda: "save"
    window.retranslate_limit_btn.click()
    assert emitted == [("happy alpha", 22)]


def test_main_window_retranslate_limited_opens_translate_dialog_and_refreshes_review(
    qtbot, providers, fake_llm, no_boxes, monkeypatch
):
    from .test_main_window import make_window, select_row

    providers.translate("fake", packages=["Alpha Mod"], log=lambda *_: None)
    win = make_window(qtbot, providers.cfg)
    select_row(win, "Alpha Mod")

    win.open_review()
    rv = win._review
    assert isinstance(rv, ReviewWindow)

    _select_source(rv, "happy alpha")
    rv.limit_spin.setValue(9)

    # Unsaved edits in review + cancel blocks opening TranslateDialog from slot too
    monkeypatch.setattr(rv, "_ask_unsaved", lambda: "cancel")
    rv.translation_edit.setPlainText("unsaved draft")
    win._retranslate_limited_from_review("happy alpha", 9)
    assert not [d for d in win._dialogs if isinstance(d, TranslateDialog)]

    monkeypatch.setattr(rv, "_ask_unsaved", lambda: "discard")
    rv.retranslate_limit_btn.click()

    dlg = next(d for d in win._dialogs if isinstance(d, TranslateDialog))
    assert dlg.packages == ["Alpha Mod"]
    assert dlg.texts == {"happy alpha"}
    assert dlg.max_chars == {"happy alpha": 9}
    assert dlg.windowModality() == Qt.WindowModality.ApplicationModal
    assert dlg.length_hint.text() == "Manual limit: 9 characters"

    # Run the dialog -> persists max_chars=9 in memory and reloads ReviewWindow
    with qtbot.waitSignal(dlg.translated, timeout=10000):
        dlg.start()
    dlg.close()

    row = rv.current_row()
    assert row["source"] == "happy alpha"
    assert row["max_chars"] == 9
    assert row["dst_chars"] == len("DE happy alpha")
    assert rv.limit_spin.value() == 9
    assert not rv.clear_limit_btn.isHidden()
    assert rv.length_label.text() == "Source 11 · Translation 14 / max 9 (manual)"
    assert rv.length_label.property("role") == "error"

    # Existing "Re-translate selected…" still opens TranslateDialog without manual max_chars
    rv.retranslate_btn.click()
    dlg_normal = next(d for d in win._dialogs if isinstance(d, TranslateDialog))
    assert dlg_normal.texts == {"happy alpha"}
    assert dlg_normal.max_chars is None
    dlg_normal.close()

    # _drop_review disconnects retranslate_limited cleanly
    win._drop_review()
    rv.retranslate_limited.emit("happy alpha", 9)
    assert not [d for d in win._dialogs if isinstance(d, TranslateDialog)]
    win.show_packages()


def test_fast_search_scopes_and_too_long_on_many_rows(qtbot):
    import time

    rows = [
        {
            "source": f"SrcOnly {i}",
            "src_chars": len(f"SrcOnly {i}"),
            "translation": f"DstOnly {i}" + (" extra long tail" if i % 10 == 0 else "") if i % 2 else "",
            "dst_chars": len(f"DstOnly {i}" + (" extra long tail" if i % 10 == 0 else "")) if i % 2 else 0,
            "max_chars": None,
            "status": "translated" if i % 2 else "open",
            "model": "m" if i % 2 else "",
            "packages": ["Pkg"],
        }
        for i in range(20_000)
    ]
    t0 = time.perf_counter()
    model = ReviewModel(rows)
    model.set_length_rule(True, DEFAULT_TIERS)
    proxy = ReviewFilter()
    proxy.setSourceModel(model)

    for scope, needle, expected in (
        (SCOPE_SOURCE, "srconly 1999", 11),
        (SCOPE_SOURCE, "dstonly", 0),
        (SCOPE_TRANSLATION, "dstonly 1999", 6),
        (SCOPE_TRANSLATION, "srconly", 0),
        (SCOPE_BOTH, "dstonly 1999", 6),
    ):
        proxy.set_scope(scope)
        proxy.set_text(needle)
        assert proxy.rowCount() == expected

    proxy.set_text("")
    proxy.set_status(TOO_LONG)
    assert proxy.rowCount() == 0  # i % 10 == 0 is even -> open (no translation)
    # Odd multiples of 5 have translations; add a manual limit on row 1
    model.update_row(1, max_chars=3)
    assert proxy.rowCount() == 1
    assert time.perf_counter() - t0 < 3.0
