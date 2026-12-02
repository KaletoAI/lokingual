"""Central GUI theme: light and dark tokens, Fusion palette/QSS, roles and status colours."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QWidget

ThemeMode = Literal["system", "light", "dark"]
Scheme = Literal["light", "dark"]

SPACE_XS = 4
SPACE_SM = 8
SPACE_MD = 12
SPACE_LG = 16
RADIUS = 6


@dataclass(frozen=True)
class Tokens:
    window: str
    surface: str
    surface_alt: str
    border: str
    text: str
    muted: str
    accent: str
    accent_hover: str
    accent_fg: str
    error: str
    error_bg: str
    warning: str
    warning_bg: str
    success: str
    success_bg: str


LIGHT = Tokens(
    window="#f5f7fa",
    surface="#ffffff",
    surface_alt="#edf0f5",
    border="#d4dae3",
    text="#181d26",
    muted="#5c6675",
    accent="#2563eb",
    accent_hover="#1d4ed8",
    accent_fg="#ffffff",
    error="#c62828",
    error_bg="#fdecea",
    warning="#9a5700",
    warning_bg="#fff4e5",
    success="#1b7a34",
    success_bg="#e7f6ec",
)

DARK = Tokens(
    window="#15181e",
    surface="#1e222b",
    surface_alt="#262c37",
    border="#343c4a",
    text="#e6eaf2",
    muted="#96a1b3",
    accent="#3b82f6",
    accent_hover="#60a5fa",
    accent_fg="#ffffff",
    error="#ff6b6b",
    error_bg="#3a1d22",
    warning="#ffb74d",
    warning_bg="#392913",
    success="#66bb6a",
    success_bg="#183220",
)

_STATUS_LIGHT: dict[str, tuple[str, str]] = {
    "open": ("#eef1f6", "#3f4856"),
    "translated": ("#e7f6ec", "#146329"),
    "reviewed": ("#e8f0fe", "#1a4fb5"),
    "refused": ("#fff4e5", "#8a4d00"),
    "failed": ("#fdecea", "#b32020"),
    "stale": ("#f3e8fd", "#6b21a8"),
}

_STATUS_DARK: dict[str, tuple[str, str]] = {
    "open": ("#272d38", "#c8d0de"),
    "translated": ("#183220", "#7ad47e"),
    "reviewed": ("#1a2c47", "#8ab4f8"),
    "refused": ("#392913", "#ffb74d"),
    "failed": ("#3a1d22", "#ff8080"),
    "stale": ("#2e1f3f", "#d8b4fe"),
}

_STATUS_QCOLORS: dict[Scheme, dict[str, tuple[QColor, QColor]]] = {
    "light": {k: (QColor(bg), QColor(fg)) for k, (bg, fg) in _STATUS_LIGHT.items()},
    "dark": {k: (QColor(bg), QColor(fg)) for k, (bg, fg) in _STATUS_DARK.items()},
}

_mode: ThemeMode = "system"
_scheme: Scheme = "light"
_tokens: Tokens = LIGHT
_applied: bool = False
_connected_hints: object | None = None


def effective_scheme(mode: str = "system") -> Scheme:
    """Resolve ``mode`` ('system', 'light', 'dark') to 'light' or 'dark' (Unknown -> 'light')."""
    if mode == "dark":
        return "dark"
    if mode == "light":
        return "light"
    hints = QGuiApplication.styleHints() if QGuiApplication.instance() is not None else None
    if hints is not None and hints.colorScheme() == Qt.ColorScheme.Dark:
        return "dark"
    return "light"


def current_mode() -> ThemeMode:
    return _mode


def current_scheme() -> Scheme:
    return _scheme


def current_tokens() -> Tokens:
    return _tokens


def is_applied() -> bool:
    return _applied


def _build_palette(t: Tokens) -> QPalette:
    pal = QPalette(QColor(t.window))
    win = QColor(t.window)
    surface = QColor(t.surface)
    surface_alt = QColor(t.surface_alt)
    border = QColor(t.border)
    text = QColor(t.text)
    muted = QColor(t.muted)
    accent = QColor(t.accent)
    accent_fg = QColor(t.accent_fg)

    pal.setColor(QPalette.ColorRole.Window, win)
    pal.setColor(QPalette.ColorRole.WindowText, text)
    pal.setColor(QPalette.ColorRole.Base, surface)
    pal.setColor(QPalette.ColorRole.AlternateBase, surface_alt)
    pal.setColor(QPalette.ColorRole.Text, text)
    pal.setColor(QPalette.ColorRole.Button, surface)
    pal.setColor(QPalette.ColorRole.ButtonText, text)
    pal.setColor(QPalette.ColorRole.BrightText, accent_fg)
    pal.setColor(QPalette.ColorRole.Highlight, accent)
    pal.setColor(QPalette.ColorRole.HighlightedText, accent_fg)
    pal.setColor(QPalette.ColorRole.ToolTipBase, surface_alt)
    pal.setColor(QPalette.ColorRole.ToolTipText, text)
    pal.setColor(QPalette.ColorRole.PlaceholderText, muted)
    pal.setColor(QPalette.ColorRole.Link, accent)
    pal.setColor(QPalette.ColorRole.LinkVisited, QColor(t.accent_hover))
    pal.setColor(QPalette.ColorRole.Mid, border)
    pal.setColor(QPalette.ColorRole.Dark, border)
    pal.setColor(QPalette.ColorRole.Light, surface_alt)
    pal.setColor(QPalette.ColorRole.Midlight, surface_alt)

    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, muted)
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, muted)
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, muted)
    return pal


def _build_qss(t: Tokens) -> str:
    return f"""
QGroupBox {{
    border: 1px solid {t.border};
    border-radius: {RADIUS}px;
    margin-top: {SPACE_SM}px;
    padding-top: {SPACE_XS}px;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: {SPACE_SM}px;
    padding: 0 {SPACE_XS}px;
    color: {t.muted};
}}
QLineEdit, QPlainTextEdit, QSpinBox, QComboBox {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border};
    border-radius: {RADIUS}px;
    padding: 2px 6px;
}}
QComboBox QLineEdit, QAbstractSpinBox QLineEdit {{
    border: none;
    padding: 0;
    background: transparent;
}}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus {{
    border: 1px solid {t.accent};
}}
QLineEdit:disabled, QPlainTextEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{
    background-color: {t.surface_alt};
    color: {t.muted};
}}
QPushButton {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border};
    border-radius: {RADIUS}px;
    padding: 3px {SPACE_SM}px;
}}
QPushButton:hover {{
    background-color: {t.surface_alt};
    border-color: {t.accent};
}}
QPushButton:pressed {{
    background-color: {t.surface_alt};
}}
QPushButton:focus {{
    border-color: {t.accent};
}}
QPushButton:disabled {{
    background-color: {t.surface_alt};
    color: {t.muted};
    border-color: {t.border};
}}
QPushButton[role="primary"] {{
    background-color: {t.accent};
    color: {t.accent_fg};
    border: 1px solid {t.accent};
}}
QPushButton[role="primary"]:hover {{
    background-color: {t.accent_hover};
    border-color: {t.accent_hover};
}}
QPushButton[role="primary"]:focus {{
    border-color: {t.accent_hover};
}}
QPushButton[role="primary"]:disabled {{
    background-color: {t.surface_alt};
    color: {t.muted};
    border-color: {t.border};
}}
QLabel[role="error"] {{
    color: {t.error};
}}
QLabel[role="warning"] {{
    color: {t.warning};
}}
QLabel[role="success"] {{
    color: {t.success};
}}
QLabel[role="muted"] {{
    color: {t.muted};
}}
QLabel[role="banner-error"] {{
    background-color: {t.error_bg};
    color: {t.error};
    border-radius: {RADIUS}px;
    padding: 6px {SPACE_SM}px;
}}
QLabel[role="banner-warning"] {{
    background-color: {t.warning_bg};
    color: {t.warning};
    border-radius: {RADIUS}px;
    padding: 6px {SPACE_SM}px;
}}
QLabel[role="banner-success"] {{
    background-color: {t.success_bg};
    color: {t.success};
    border-radius: {RADIUS}px;
    padding: 6px {SPACE_SM}px;
}}
"""


def _apply_resolved(app: QApplication, mode: ThemeMode, scheme: Scheme) -> None:
    global _mode, _scheme, _tokens, _applied
    _mode = mode
    _scheme = scheme
    _tokens = DARK if scheme == "dark" else LIGHT
    _applied = True
    app.setStyle("Fusion")
    app.setPalette(_build_palette(_tokens))
    app.setStyleSheet(_build_qss(_tokens))
    for widget in app.topLevelWidgets():
        style = widget.style()
        if style is not None:
            style.unpolish(widget)
            style.polish(widget)
        widget.update()


def _on_system_scheme_changed(scheme: Qt.ColorScheme | None = None) -> None:
    if _mode != "system":
        return
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    if scheme == Qt.ColorScheme.Dark:
        resolved: Scheme = "dark"
    elif scheme == Qt.ColorScheme.Light:
        resolved = "light"
    else:
        resolved = effective_scheme("system")
    _apply_resolved(app, "system", resolved)


def apply_theme(app: QApplication, mode: str = "system") -> None:
    """Apply Fusion style, token palette and global QSS for ``mode`` ('system' | 'light' | 'dark')."""
    global _connected_hints
    clean_mode: ThemeMode = mode if mode in ("system", "light", "dark") else "system"  # type: ignore[assignment]
    if clean_mode == "system":
        hints = app.styleHints()
        if hints is not None and _connected_hints is not hints:
            hints.colorSchemeChanged.connect(_on_system_scheme_changed)
            _connected_hints = hints
    _apply_resolved(app, clean_mode, effective_scheme(clean_mode))


def set_role(widget: QWidget, role: str | None) -> None:
    """Set the semantic QSS ``role`` property on ``widget`` and re-polish it."""
    widget.setProperty("role", role)
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def status_colors(status: str, scheme: Scheme | None = None) -> tuple[QColor, QColor]:
    """Return ``(background, foreground)`` QColors for a translation status in the active scheme."""
    table = _STATUS_QCOLORS[scheme or _scheme]
    return table.get(status, table["open"])


def relative_luminance(color: QColor | str) -> float:
    """WCAG 2.x relative luminance (0.0 .. 1.0) of an sRGB colour."""
    c = color if isinstance(color, QColor) else QColor(color)

    def linear(v: float) -> float:
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * linear(c.redF()) + 0.7152 * linear(c.greenF()) + 0.0722 * linear(c.blueF())


def contrast_ratio(c1: QColor | str, c2: QColor | str) -> float:
    """WCAG 2.x contrast ratio (1.0 .. 21.0) between two colours."""
    l1, l2 = relative_luminance(c1), relative_luminance(c2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)
