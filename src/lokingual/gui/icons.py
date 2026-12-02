"""Offline, theme-aware 24×24 stroke SVG icons rendered on demand via QIconEngine."""
from __future__ import annotations

import os

from PySide6.QtCore import QByteArray, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QGuiApplication, QIcon, QIconEngine, QImage, QPainter, QPixmap

from .theme import current_tokens


def _svg(body: str) -> str:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">'
        f'<g fill="none" stroke="{{color}}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{body}</g>'
        "</svg>"
    )


_SVGS: dict[str, str] = {
    "scan": _svg(
        '<path d="M4 11a8 8 0 0 1 14.5-4.5"/><polyline points="19 3 19 7 15 7"/>'
        '<path d="M20 13a8 8 0 0 1-14.5 4.5"/><polyline points="5 21 5 17 9 17"/>'
    ),
    "translate": _svg(
        '<path d="M3 15l3.5-9L10 15"/><line x1="4.3" y1="12" x2="8.7" y2="12"/>'
        '<line x1="12" y1="9" x2="21" y2="9"/><line x1="16.5" y1="6" x2="16.5" y2="9"/>'
        '<path d="M19 9c-1 4.5-3.5 7.5-7 9.5"/><path d="M14 11.5c1.5 3 4 5.5 7 7"/>'
    ),
    "review": _svg(
        '<polyline points="3.5 7 5.5 9 8.5 5.5"/><line x1="12" y1="7" x2="20" y2="7"/>'
        '<polyline points="3.5 13 5.5 15 8.5 11.5"/><line x1="12" y1="13" x2="20" y2="13"/>'
        '<line x1="4" y1="19" x2="8" y2="19"/><line x1="12" y1="19" x2="20" y2="19"/>'
    ),
    "deploy": _svg(
        '<path d="M4 11v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/>'
        '<line x1="12" y1="15" x2="12" y2="3"/><polyline points="8 7 12 3 16 7"/>'
    ),
    "export": _svg(
        '<path d="M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/>'
        '<line x1="12" y1="14" x2="12" y2="4"/><polyline points="8 8 12 4 16 8"/>'
    ),
    "settings": _svg(
        '<line x1="4" y1="7" x2="9" y2="7"/><line x1="13" y1="7" x2="20" y2="7"/><circle cx="11" cy="7" r="2"/>'
        '<line x1="4" y1="12" x2="13" y2="12"/><line x1="17" y1="12" x2="20" y2="12"/><circle cx="15" cy="12" r="2"/>'
        '<line x1="4" y1="17" x2="7" y2="17"/><line x1="11" y1="17" x2="20" y2="17"/><circle cx="9" cy="17" r="2"/>'
    ),
    "cancel": _svg(
        '<circle cx="12" cy="12" r="9"/>'
        '<line x1="9" y1="9" x2="15" y2="15"/><line x1="15" y1="9" x2="9" y2="15"/>'
    ),
    "stop": _svg(
        '<circle cx="12" cy="12" r="9"/>'
        '<line x1="9" y1="9" x2="15" y2="15"/><line x1="15" y1="9" x2="9" y2="15"/>'
    ),
    "log": _svg(
        '<rect x="3" y="4" width="18" height="16" rx="2"/>'
        '<line x1="7" y1="9" x2="17" y2="9"/>'
        '<line x1="7" y1="13" x2="17" y2="13"/>'
        '<line x1="7" y1="17" x2="13" y2="17"/>'
    ),
    "search": _svg(
        '<circle cx="11" cy="11" r="6.5"/><line x1="16" y1="16" x2="20.5" y2="20.5"/>'
    ),
    "warning": _svg(
        '<path d="M12 4L3 20h18L12 4z"/>'
        '<line x1="12" y1="10" x2="12" y2="14"/><circle cx="12" cy="17" r="0.5" fill="{color}"/>'
    ),
    "error": _svg(
        '<circle cx="12" cy="12" r="9"/>'
        '<line x1="12" y1="8" x2="12" y2="13"/><circle cx="12" cy="16.5" r="0.5" fill="{color}"/>'
    ),
    "success": _svg(
        '<circle cx="12" cy="12" r="9"/><polyline points="8.5 12.5 11 15 16 9.5"/>'
    ),
    "info": _svg(
        '<circle cx="12" cy="12" r="9"/>'
        '<line x1="12" y1="11.5" x2="12" y2="16"/><circle cx="12" cy="8" r="0.5" fill="{color}"/>'
    ),
    "folder": _svg(
        '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7z"/>'
    ),
    "package": _svg(
        '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3z"/>'
        '<polyline points="4 7.5 12 12 20 7.5"/><line x1="12" y1="12" x2="12" y2="21"/>'
    ),
    "empty": _svg(
        '<path d="M4 13l2.5-7h11L20 13v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-5z"/>'
        '<path d="M4 13h4.5l1.5 2.5h4L15.5 13H20"/>'
    ),
}

ICON_NAMES: tuple[str, ...] = tuple(_SVGS.keys())


def _svg_renderer_cls():
    try:
        from PySide6.QtSvg import QSvgRenderer
    except ImportError:
        return None
    return QSvgRenderer


def _resolve_color(role: str | None, mode: QIcon.Mode, state: QIcon.State = QIcon.State.Off) -> str:
    t = current_tokens()
    if mode == QIcon.Mode.Disabled:
        return t.muted
    if role == "nav":
        return t.accent if state == QIcon.State.On else t.text
    if role == "primary":
        return t.accent_fg
    if role == "warning":
        return t.warning
    if role == "error":
        return t.error
    if role == "success":
        return t.success
    if role == "muted":
        return t.muted
    if role == "info":
        return t.accent
    if mode == QIcon.Mode.Selected:
        return t.accent_fg
    return t.text


class _SvgIconEngine(QIconEngine):
    """Renders a stroke SVG template at paint time with the active theme's token colour."""

    def __init__(self, name: str, template: str, role: str | None = None):
        super().__init__()
        self._name = name
        self._template = template
        self._role = role

    def clone(self) -> QIconEngine:
        return _SvgIconEngine(self._name, self._template, self._role)

    def actualSize(self, size: QSize, mode: QIcon.Mode, state: QIcon.State) -> QSize:  # noqa: N802
        return size

    def availableSizes(  # noqa: N802
        self, mode: QIcon.Mode = QIcon.Mode.Normal, state: QIcon.State = QIcon.State.Off
    ) -> list[QSize]:
        return [QSize(16, 16), QSize(24, 24), QSize(32, 32), QSize(40, 40)]

    def _render(
        self, size: QSize, mode: QIcon.Mode, dpr: float, state: QIcon.State = QIcon.State.Off
    ) -> QPixmap:
        renderer_cls = _svg_renderer_cls()
        if renderer_cls is None or not size.isValid() or size.width() <= 0 or size.height() <= 0:
            return QPixmap()
        scale = float(dpr) if dpr and dpr > 0 else 1.0
        pw = max(1, round(size.width() * scale))
        ph = max(1, round(size.height() * scale))
        color = _resolve_color(self._role, mode, state)
        svg_bytes = QByteArray(self._template.format(color=color).encode("utf-8"))
        renderer = renderer_cls(svg_bytes)
        if not renderer.isValid():
            return QPixmap()
        image = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        renderer.render(painter, QRectF(0, 0, pw, ph))
        painter.end()
        pm = QPixmap.fromImage(image)
        pm.setDevicePixelRatio(scale)
        return pm

    def pixmap(self, size: QSize, mode: QIcon.Mode, state: QIcon.State) -> QPixmap:
        return self._render(size, mode, 1.0, state)

    def scaledPixmap(self, size: QSize, mode: QIcon.Mode, state: QIcon.State, scale: float) -> QPixmap:  # noqa: N802
        return self._render(size, mode, scale, state)

    def paint(self, painter: QPainter, rect: QRect, mode: QIcon.Mode, state: QIcon.State) -> None:
        device = painter.device()
        dpr = device.devicePixelRatioF() if device is not None else 1.0
        pm = self._render(rect.size(), mode, dpr, state)
        if not pm.isNull():
            painter.drawPixmap(rect, pm)


def icon(name: str, role: str | None = None) -> QIcon:
    """Return a theme-aware QIcon for ``name`` (raises ValueError on unknown names)."""
    if name not in _SVGS:
        raise ValueError(f"Unknown icon name: {name!r}")
    if _svg_renderer_cls() is None:
        return QIcon()
    return QIcon(_SvgIconEngine(name, _SVGS[name], role))


APP_ICON_SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)
_APP_ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "lokingual.svg")


def app_icon() -> QIcon:
    """Render ``resources/lokingual.svg`` into a multi-size QIcon (empty QIcon if QtSvg is unavailable)."""
    renderer_cls = _svg_renderer_cls()
    if renderer_cls is None or QGuiApplication.instance() is None:
        return QIcon()
    try:
        with open(_APP_ICON_PATH, "rb") as f:
            svg_bytes = QByteArray(f.read())
    except OSError:
        return QIcon()
    renderer = renderer_cls(svg_bytes)
    if not renderer.isValid():
        return QIcon()
    out = QIcon()
    for px in APP_ICON_SIZES:
        image = QImage(px, px, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        renderer.render(painter, QRectF(0, 0, px, px))
        painter.end()
        out.addPixmap(QPixmap.fromImage(image))
    return out
