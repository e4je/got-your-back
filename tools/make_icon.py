"""Generate assets/mailvault.ico from the brand SVG.

The .ico is a binary file and is not committed to the repository, so CI
(and anyone building from a fresh checkout) regenerates it here.  Renders
the SVG at each icon size with QtSvg and assembles a PNG-compressed ICO
with the same seven sizes as the locally built icon.
"""
import os
import struct
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
SVG = ROOT / "assets" / "mailvault-icon-modern-1.svg"
ICO = ROOT / "assets" / "mailvault.ico"
SIZES = (16, 24, 32, 48, 64, 128, 256)


def render_pngs():
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QGuiApplication, QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    app = QGuiApplication.instance() or QGuiApplication([])
    renderer = QSvgRenderer(str(SVG))
    if not renderer.isValid():
        raise SystemExit(f"invalid SVG: {SVG}")
    pngs = []
    for size in SIZES:
        image = QImage(size, size, QImage.Format.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        renderer.render(painter)
        painter.end()
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buffer, "PNG"):
            raise SystemExit(f"failed to render {size}x{size} icon")
        buffer.close()
        pngs.append(bytes(data))
    return pngs


def main():
    pngs = render_pngs()
    header = struct.pack("<HHH", 0, 1, len(SIZES))
    offset = len(header) + 16 * len(SIZES)
    entries = b""
    for size, png in zip(SIZES, pngs):
        entries += struct.pack(
            "<BBBBHHII",
            size % 256, size % 256, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
    ICO.write_bytes(header + entries + b"".join(pngs))
    print(f"wrote {ICO} ({ICO.stat().st_size} bytes, sizes {SIZES})")


if __name__ == "__main__":
    sys.exit(main())
