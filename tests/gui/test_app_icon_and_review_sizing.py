"""Tests for the app icon, launcher installation script, FitScrollBody and review details sizing."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QRect, QSettings, QSize, Qt
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import QApplication, QFormLayout, QLabel, QScrollArea, QVBoxLayout

import lokingual.gui.app as app_mod
import lokingual.gui.main_window as mw
import lokingual.gui.review_window as rw
from lokingual.gui.icons import APP_ICON_SIZES, _APP_ICON_PATH, app_icon
from lokingual.gui.review_window import EDITOR_HEIGHT_KEY, ReviewWindow
from lokingual.gui.util import FitScrollBody
from lokingual.gui.widgets import CompactEdit

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolated_qsettings(tmp_path, monkeypatch):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))
    return path


def _make_rich_row(workspace, *, include_prev_and_suggestion: bool = True) -> str:
    """Populate a rich row on ``happy alpha`` and return its source text."""
    source = "happy alpha"
    mem = workspace.memory
    if include_prev_and_suggestion:
        mem.set(source, "Frühere Übersetzung " * 30, "translated", "old-model", "fake")
    mem.set(source, "Aktuelle Übersetzung mit Details.\nZweite Zeile.", "translated", "main-model", "fake")
    e = mem.get(source)
    assert e is not None
    e["refused_by"] = ["strict-model-a", "strict-model-b"]
    e["last_output"] = ("Modell-Ausgabe mit Fehler und langem Text. " * 14).strip()   # ~600 chars (> 450)
    if include_prev_and_suggestion:
        e["suggestion"] = ("Alter Vorschlag vor der Änderung des Quelltextes. " * 25).strip()
    mem.save()
    return source


# ------------------------------------------------------------------ A) App icon & launcher
def test_app_icon_svg_has_no_text_and_renders_all_sizes(qapp, monkeypatch):
    svg_path = Path(_APP_ICON_PATH)
    assert svg_path.is_file()
    svg_text = svg_path.read_text(encoding="utf-8")
    lower = svg_text.lower()
    assert 'viewbox="0 0 256 256"' in lower
    assert "<text" not in lower
    assert "<filter" not in lower
    assert "<image" not in lower

    ic = app_icon()
    assert not ic.isNull()
    assert APP_ICON_SIZES == (16, 24, 32, 48, 64, 128, 256)
    avail = {(s.width(), s.height()) for s in ic.availableSizes()}
    assert avail == {(px, px) for px in (16, 24, 32, 48, 64, 128, 256)}

    for px in (16, 256):
        img = ic.pixmap(QSize(px, px)).toImage()
        assert img.width() == px and img.height() == px
        centre = img.pixelColor(px // 2, px // 2)
        assert centre.alpha() > 200

    monkeypatch.setitem(sys.modules, "PySide6.QtSvg", None)
    fallback = app_icon()
    assert isinstance(fallback, QIcon) and fallback.isNull()


def test_app_main_sets_desktop_file_name_and_icon_before_show(qapp, cfg, monkeypatch):
    old_desktop = QGuiApplication.desktopFileName()
    old_icon = qapp.windowIcon()
    seen: dict[str, object] = {}

    class DummyWindow:
        def __init__(self, c):
            seen["cfg"] = c
            seen["desktop_at_init"] = QGuiApplication.desktopFileName()
            seen["icon_null_at_init"] = QApplication.instance().windowIcon().isNull()

        def show(self):
            seen["desktop_at_show"] = QGuiApplication.desktopFileName()
            seen["icon_null_at_show"] = QApplication.instance().windowIcon().isNull()

        def shutdown(self):
            seen["shutdown"] = True

    try:
        QGuiApplication.setDesktopFileName("")
        qapp.setWindowIcon(QIcon())
        monkeypatch.setattr(app_mod, "Config", lambda: cfg)
        monkeypatch.setattr(app_mod, "MainWindow", DummyWindow)
        monkeypatch.setattr(QApplication, "exec", lambda self: 0)
        assert app_mod.main() == 0
        assert seen["desktop_at_init"] == "lokingual"
        assert seen["desktop_at_show"] == "lokingual"
        assert seen["icon_null_at_init"] is False
        assert seen["icon_null_at_show"] is False
        assert seen["shutdown"] is True
        assert QGuiApplication.desktopFileName() == "lokingual"
    finally:
        QGuiApplication.setDesktopFileName(old_desktop)
        qapp.setWindowIcon(old_icon)


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh and .desktop entries are Linux-only")
def test_run_sh_bash_syntax_and_desktop_entry_install(tmp_path):
    subprocess.run(["bash", "-n", str(REPO_ROOT / "run.sh")], check=True)
    if sys.platform != "linux":
        return

    app_dir = tmp_path / "dir with spaces" / "lokingual"
    (app_dir / "src" / "lokingual" / "gui" / "resources").mkdir(parents=True)
    (app_dir / ".venv" / "bin").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "run.sh", app_dir / "run.sh")
    shutil.copy2(
        REPO_ROOT / "src" / "lokingual" / "gui" / "resources" / "lokingual.svg",
        app_dir / "src" / "lokingual" / "gui" / "resources" / "lokingual.svg",
    )
    for exe in ("python", "lokingual-gui", "lokingual"):
        stub = app_dir / ".venv" / "bin" / exe
        stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)

    home_dir = tmp_path / "home"
    data_dir = tmp_path / "xdg_data"
    home_dir.mkdir()
    env = {
        **os.environ,
        "HOME": str(home_dir),
        "XDG_DATA_HOME": str(data_dir),
    }

    first = subprocess.run(
        [str(app_dir / "run.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    desktop_file = data_dir / "applications" / "lokingual.desktop"
    icon_file = data_dir / "icons" / "hicolor" / "scalable" / "apps" / "lokingual.svg"
    assert f"Installed launcher entry: {desktop_file}" in first.stdout
    assert desktop_file.is_file() and icon_file.is_file()
    assert icon_file.read_bytes() == (REPO_ROOT / "src" / "lokingual" / "gui" / "resources" / "lokingual.svg").read_bytes()

    content = desktop_file.read_text(encoding="utf-8")
    lines = dict(line.split("=", 1) for line in content.splitlines() if "=" in line)
    assert content.splitlines()[0] == "[Desktop Entry]"
    assert lines["Type"] == "Application"
    assert lines["Name"] == "Lokingual"
    assert lines["Comment"] == "Translate game mods with LLMs"
    assert lines["Exec"] == f'"{(app_dir / "run.sh").resolve()}"'
    assert lines["Icon"] == "lokingual"
    assert lines["Terminal"] == "false"
    assert lines["Categories"] == "Utility;Development;"
    assert lines["StartupWMClass"] == "lokingual"
    assert lines["StartupNotify"] == "true"

    # Second run with identical content does not rewrite or print again
    second = subprocess.run(
        [str(app_dir / "run.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert second.stdout == ""

    # --cli path does not install launcher files
    cli_data = tmp_path / "cli_data"
    subprocess.run(
        [str(app_dir / "run.sh"), "--cli", "games"],
        env={**env, "XDG_DATA_HOME": str(cli_data)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert not (cli_data / "applications" / "lokingual.desktop").exists()

    # Read-only HOME skips silently without aborting GUI launch
    ro_home = tmp_path / "ro_home"
    ro_home.mkdir()
    ro_home.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        ro_env = {**os.environ, "HOME": str(ro_home)}
        ro_env.pop("XDG_DATA_HOME", None)
        res = subprocess.run([str(app_dir / "run.sh")], env=ro_env, capture_output=True, text=True, check=True)
        assert res.stdout == ""
    finally:
        ro_home.chmod(stat.S_IRWXU)


# ------------------------------------------------------------------ B) FitScrollBody & long info texts
def test_fit_scroll_body_reports_real_height_and_activates_scrollbar(qtbot):
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    body = FitScrollBody()
    lay = QVBoxLayout(body)
    lay.setContentsMargins(0, 0, 0, 0)
    form = QFormLayout()
    src = CompactEdit(4, body)
    dst = CompactEdit(5, body)
    ctx = QLabel("keyed", body)
    ctx.setWordWrap(True)
    by = QLabel("main-model · provider: fake", body)
    by.setWordWrap(True)
    ref = QLabel("strict-a, strict-b", body)
    ref.setWordWrap(True)
    long_lbl = QLabel(
        ("Very long model output that wraps across multiple lines.\n" * 14).strip(), body
    )
    long_lbl.setWordWrap(True)
    form.addRow("Source:", src)
    form.addRow("Translation:", dst)
    form.addRow("Context:", ctx)
    form.addRow("Translated by:", by)
    form.addRow("Refused by:", ref)
    form.addRow("Last output:", long_lbl)
    lay.addLayout(form)
    scroll.setWidget(body)
    qtbot.addWidget(scroll)

    scroll.resize(828, 229)
    scroll.show()
    qtbot.waitExposed(scroll)
    vp_w = scroll.viewport().width()
    reported = body.heightForWidth(vp_w)
    needed_min = (
        src.minimumSizeHint().height()
        + dst.minimumSizeHint().height()
        + ctx.heightForWidth(ctx.width())
        + by.heightForWidth(by.width())
        + ref.heightForWidth(ref.width())
        + long_lbl.heightForWidth(long_lbl.width())
    )
    assert reported >= needed_min > scroll.viewport().height()
    assert scroll.verticalScrollBar().maximum() > 0


def test_long_info_texts_clamped_labels_tooltip_resize_and_full_use_suggestion(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    monkeypatch.setattr(rw, "available_screen_geometry", lambda _w: QRect(0, 0, 1920, 1080))
    source = "happy alpha"
    long_prev = ("Vorheriger Satz Nummer eins zwei drei vier fünf sechs sieben acht. " * 35).strip()
    long_sugg = ("Alter langer Vorschlag mit vielen Wörtern zum Testen der Übernahme. " * 35).strip()
    long_out = ("Fehlerhafte Modellausgabe Zeile für Zeile mit sehr viel Text. " * 35).strip()

    mem = workspace.memory
    mem.set(source, long_prev, "translated", "m1", "fake")
    mem.set(source, "Aktuell", "translated", "m2", "fake")
    e = mem.get(source)
    assert e is not None
    e["status"] = "stale"
    e["suggestion"] = long_sugg
    e["last_output"] = long_out
    mem.save()

    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    w.resize(1000, 750)
    w.show()
    qtbot.waitExposed(w)

    for i in range(w.model.rowCount()):
        if w.model.row_dict(i)["source"] == source:
            w.select_source_row(i)
            break

    # Last output is a read-only CompactEdit(3) with its own scrollbar and full text
    assert isinstance(w.last_output_edit, CompactEdit)
    assert w.last_output_edit.isReadOnly()
    assert w.last_output_edit._lines == 3
    assert w.last_output_edit.toPlainText() == long_out
    assert w.last_output_edit.verticalScrollBar().maximum() > 0

    # Previous and Suggestion show <= 3 wrapped lines, elided with '…', full text in tooltip
    for lbl, expected_sub in ((w.previous_label, long_prev), (w.suggestion_label, long_sugg)):
        shown = lbl.text()
        assert expected_sub in lbl.toolTip()
        assert len(shown.splitlines()) <= 3
        assert shown.endswith("…")
        fm = lbl.fontMetrics()
        max_px = 3 * fm.lineSpacing() + 12
        assert lbl.height() <= max_px

    narrow_sugg = w.suggestion_label.text()
    w.resize(650, 750)
    qtbot.wait(20)
    renarrowed_sugg = w.suggestion_label.text()
    assert len(renarrowed_sugg) < len(narrow_sugg)
    assert len(renarrowed_sugg.splitlines()) <= 3 and renarrowed_sugg.endswith("…")
    assert w.suggestion_label.toolTip() == long_sugg

    w.resize(1200, 750)
    qtbot.wait(20)
    rewidened_sugg = w.suggestion_label.text()
    assert len(rewidened_sugg) > len(renarrowed_sugg)
    assert len(rewidened_sugg.splitlines()) <= 3 and rewidened_sugg.endswith("…")

    # "Use suggestion" inserts the FULL suggestion text, not the elided text
    assert w.use_suggestion_btn.isEnabled()
    w.use_suggestion_btn.click()
    assert w.translation_edit.toPlainText() == long_sugg


# ------------------------------------------------------------------ B) Pane & window sizing
def test_open_review_at_1000x650_grows_window_keeps_6_rows_and_never_shrinks(qtbot, workspace, monkeypatch):
    screen_rect = QRect(0, 0, 1920, 1080)
    monkeypatch.setattr(mw, "available_screen_geometry", lambda _w: screen_rect)
    monkeypatch.setattr(rw, "available_screen_geometry", lambda _w: screen_rect)
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    rich_src = _make_rich_row(workspace, include_prev_and_suggestion=True)

    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    # Place near bottom edge of screen to also verify moving up when growing
    win.setGeometry(100, 420, 1000, 650)
    win.show()
    qtbot.waitExposed(win)

    win.open_review()
    rev = win._review
    assert isinstance(rev, ReviewWindow)
    for i in range(rev.model.rowCount()):
        if rev.model.row_dict(i)["source"] == rich_src:
            rev.select_source_row(i)
            break

    needed = rev.needed_editor_height()
    assert win.height() > 650
    assert win.geometry().top() >= screen_rect.top()
    assert win.geometry().top() + win.height() <= screen_rect.top() + screen_rect.height()
    assert rev.editor_scroll.viewport().height() >= needed
    assert rev.editor_scroll.verticalScrollBar().maximum() == 0
    rh = rev.table.rowHeight(0)
    assert rev.table.viewport().height() >= 6 * rh

    # Selecting an open row that needs much less height must NOT shrink the editor pane
    grown_editor_h = rev.splitter.sizes()[1]
    short_row = next(i for i in range(rev.model.rowCount()) if rev.model.row_dict(i)["status"] == "open")
    rev.select_source_row(short_row)
    assert rev.needed_editor_height() < grown_editor_h
    assert rev.splitter.sizes()[1] >= grown_editor_h


@pytest.mark.parametrize("reason", ["small_screen", "maximized"])
def test_open_review_at_1000x650_falls_back_to_scrolling_when_cannot_grow(qtbot, workspace, monkeypatch, reason):
    if reason == "small_screen":
        small_rect = QRect(0, 0, 1000, 650)
        monkeypatch.setattr(mw, "available_screen_geometry", lambda _w: small_rect)
        monkeypatch.setattr(rw, "available_screen_geometry", lambda _w: small_rect)
    else:
        big_rect = QRect(0, 0, 1920, 1080)
        monkeypatch.setattr(mw, "available_screen_geometry", lambda _w: big_rect)
        monkeypatch.setattr(rw, "available_screen_geometry", lambda _w: big_rect)

    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    rich_src = _make_rich_row(workspace, include_prev_and_suggestion=True)
    # Also add rule words so the rich row exceeds 284 px even at minimumSizeHint
    game = Path(workspace.install.path)
    (game / "Mods" / "alpha" / "Defs" / "r_rich.xml").write_text(
        "<Defs><RulePackDef><defName>R_rich</defName><rulePack><rulesStrings>"
        "<li>r_logentry->[w1] [w2] [w3] story text.</li>"
        "<li>w1->one</li><li>w2->two</li><li>w3->three</li>"
        "</rulesStrings></rulePack></RulePackDef></Defs>",
        encoding="utf-8",
    )
    workspace.scan()
    story_src = "[w1] [w2] [w3] story text."
    workspace.memory.set(story_src, "Prev " * 40, "translated", "m1", "fake")
    workspace.memory.set(story_src, "Cur", "translated", "m2", "fake")
    entry = workspace.memory.get(story_src)
    entry["refused_by"] = ["strict-a"]
    entry["suggestion"] = "Sugg " * 40
    entry["last_output"] = "Out " * 120
    workspace.memory.save()

    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.resize(1000, 650)
    if reason == "maximized":
        monkeypatch.setattr(win, "isMaximized", lambda: True)
    win.show()
    qtbot.waitExposed(win)
    before_size = win.size()

    win.open_review()
    rev = win._review
    assert isinstance(rev, ReviewWindow)
    for src_text in (rich_src, story_src):
        idx = next(i for i in range(rev.model.rowCount()) if rev.model.row_dict(i)["source"] == src_text)
        rev.select_source_row(idx)
        assert win.size() == before_size
        rh = rev.table.rowHeight(0)
        assert rev.table.viewport().height() >= 6 * rh
        vp_w = rev.editor_scroll.viewport().width()
        min_body_h = rev.editor_body.heightForWidth(vp_w)
        assert (
            rev.editor_scroll.viewport().height() >= min_body_h
            or rev.editor_scroll.verticalScrollBar().maximum() > 0
        )
    assert rev.editor_scroll.verticalScrollBar().maximum() > 0


def test_standalone_review_window_grows_and_clamps_to_screen(qtbot, workspace, monkeypatch):
    screen_rect = QRect(0, 0, 1920, 1080)
    monkeypatch.setattr(rw, "available_screen_geometry", lambda _w: screen_rect)
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    rich_src = _make_rich_row(workspace, include_prev_and_suggestion=True)

    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    w.setGeometry(100, 450, 1000, 620)
    w.show()
    qtbot.waitExposed(w)

    idx = next(i for i in range(w.model.rowCount()) if w.model.row_dict(i)["source"] == rich_src)
    w.select_source_row(idx)

    assert w.height() > 620
    assert w.geometry().top() + w.height() <= screen_rect.bottom() + 1
    assert w.editor_scroll.viewport().height() >= w.needed_editor_height()
    assert w.table.viewport().height() >= 6 * w.table.rowHeight(0)


def test_splitter_drag_saved_and_restored_with_grow_only(qtbot, workspace, monkeypatch):
    screen_rect = QRect(0, 0, 1920, 1080)
    monkeypatch.setattr(rw, "available_screen_geometry", lambda _w: screen_rect)
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")

    w1 = ReviewWindow(workspace, None)
    qtbot.addWidget(w1)
    w1.resize(1100, 820)
    w1.show()
    qtbot.waitExposed(w1)

    total_split = sum(w1.splitter.sizes())
    target_editor_h = 310
    w1.splitter.moveSplitter(total_split - target_editor_h, 1)
    saved = int(mw.qsettings().value(EDITOR_HEIGHT_KEY))
    assert abs(saved - target_editor_h) <= 4
    w1.close()

    # Next ReviewWindow starts at the saved splitter height on a short row
    w2 = ReviewWindow(workspace, None)
    qtbot.addWidget(w2)
    w2.resize(1100, 820)
    w2.show()
    qtbot.waitExposed(w2)
    assert abs(w2.splitter.sizes()[1] - saved) <= 2

    # When a rich row needs more than a small saved height, grow-only still enlarges it
    mw.qsettings().setValue(EDITOR_HEIGHT_KEY, 150)
    mw.qsettings().sync()
    rich_src = _make_rich_row(workspace, include_prev_and_suggestion=True)
    w3 = ReviewWindow(workspace, None)
    qtbot.addWidget(w3)
    w3.resize(1100, 820)
    w3.show()
    qtbot.waitExposed(w3)
    idx = next(i for i in range(w3.model.rowCount()) if w3.model.row_dict(i)["source"] == rich_src)
    w3.select_source_row(idx)
    assert w3.splitter.sizes()[1] >= w3.needed_editor_height() > 150


def test_first_start_80_percent_clamped_and_restored_geometry_clamped(qtbot, workspace, monkeypatch):
    from PySide6.QtGui import QScreen

    # 1) 1920x1080 via QScreen.availableGeometry -> 80% = 1536x864, centered
    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(10, 20, 1920, 1080))
    w_mid = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(w_mid)
    qtbot.waitUntil(lambda: not w_mid.is_busy(), timeout=10000)
    assert w_mid.size() == QSize(1536, 864)
    assert w_mid.geometry().topLeft().x() == 10 + (1920 - 1536) // 2
    assert w_mid.geometry().topLeft().y() == 20 + (1080 - 864) // 2

    # 2) 2560x1600 -> 80% = 2048x1280 -> clamped max 1600x1000, centered
    monkeypatch.setattr(mw, "available_screen_geometry", lambda _w: QRect(0, 0, 2560, 1600))
    w_big = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(w_big)
    qtbot.waitUntil(lambda: not w_big.is_busy(), timeout=10000)
    assert w_big.size() == QSize(1600, 1000)
    assert w_big.geometry().topLeft().x() == (2560 - 1600) // 2
    assert w_big.geometry().topLeft().y() == (1600 - 1000) // 2

    # 3) 1280x800 -> 80% = 1024x640 -> clamped min 1100x760, centered
    monkeypatch.setattr(mw, "available_screen_geometry", lambda _w: QRect(0, 0, 1280, 800))
    w_min = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(w_min)
    qtbot.waitUntil(lambda: not w_min.is_busy(), timeout=10000)
    assert w_min.size() == QSize(1100, 760)
    assert w_min.geometry().topLeft().x() == (1280 - 1100) // 2
    assert w_min.geometry().topLeft().y() == (800 - 760) // 2

    # 4) Saved geometry larger than current screen and off-screen -> clamped and centered
    # Note: QWidget.restoreGeometry also clamps to QScreen.availableGeometry() (800x600 in offscreen),
    # so test with a saved size (760x560) and a smaller current screen (700x500) + off-screen position.
    w_big.setGeometry(1500, 1200, 760, 560)
    w_big._save_state()
    screen_now = QRect(20, 30, 700, 500)
    monkeypatch.setattr(mw, "available_screen_geometry", lambda _w: screen_now)
    w_restored = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(w_restored)
    qtbot.waitUntil(lambda: not w_restored.is_busy(), timeout=10000)
    geo = w_restored.geometry()
    assert geo.size() == QSize(700, 500)
    assert geo.topLeft().x() == 20
    assert geo.topLeft().y() == 30
