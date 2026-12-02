"""Render an SVG file to a multi-size Windows .ico file using PySide6 and Pillow."""
from __future__ import annotations

import io
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)


def render_ico(svg_path: str, ico_path: str) -> None:
    if not os.path.isfile(svg_path):
        raise RuntimeError(f"SVG file not found: {svg_path}")

    try:
        from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
        from PySide6.QtGui import QGuiApplication, QImage, QPainter
        from PySide6.QtSvg import QSvgRenderer
    except ImportError as exc:
        raise RuntimeError(f"PySide6 with QtSvg is required to build the icon: {exc}") from exc

    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(f"Pillow is required to build the icon: {exc}") from exc

    try:
        with open(svg_path, "rb") as fh:
            svg_bytes = fh.read()
    except OSError as exc:
        raise RuntimeError(f"Cannot read SVG file {svg_path}: {exc}") from exc

    if not svg_bytes:
        raise RuntimeError(f"SVG file is empty: {svg_path}")

    _app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    renderer = QSvgRenderer(QByteArray(svg_bytes))
    if not renderer.isValid():
        raise RuntimeError(f"Invalid SVG content in {svg_path}")

    pil_images: list[Image.Image] = []
    for px in SIZES:
        qimg = QImage(px, px, QImage.Format.Format_ARGB32_Premultiplied)
        if qimg.isNull():
            raise RuntimeError(f"Failed to allocate {px}x{px} QImage")
        qimg.fill(Qt.GlobalColor.transparent)
        painter = QPainter(qimg)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        renderer.render(painter, QRectF(0, 0, px, px))
        painter.end()

        ba = QByteArray()
        buf = QBuffer(ba)
        if not buf.open(QIODevice.OpenModeFlag.WriteOnly) or not qimg.save(buf, "PNG"):
            raise RuntimeError(f"Failed to encode {px}x{px} icon frame as PNG")
        buf.close()

        with Image.open(io.BytesIO(bytes(ba))) as im:
            pil_images.append(im.convert("RGBA"))

    out_dir = os.path.dirname(os.path.abspath(ico_path))
    try:
        os.makedirs(out_dir, exist_ok=True)
        largest = pil_images[-1]
        others = pil_images[:-1]
        largest.save(
            ico_path,
            format="ICO",
            sizes=[(s, s) for s in SIZES],
            append_images=others,
        )
    except OSError as exc:
        raise RuntimeError(f"Cannot write ICO file {ico_path}: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("Usage: python make_icon.py <input.svg> <output.ico>", file=sys.stderr)
        return 2
    try:
        render_ico(args[0], args[1])
    except Exception as exc:
        print(f"make_icon.py: error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
