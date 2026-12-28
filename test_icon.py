"""MailVault brand icon wiring (modern option 1, chosen 2026-12-27)."""

import os
import struct
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class BrandIconAssetTests(unittest.TestCase):
    def test_ico_contains_all_sizes(self):
        data = (ROOT / "assets" / "mailvault.ico").read_bytes()
        reserved, kind, count = struct.unpack_from("<HHH", data)
        self.assertEqual((reserved, kind), (0, 1))
        sizes = set()
        for i in range(count):
            width, height = struct.unpack_from("<BB", data, 6 + i * 16)
            sizes.add((width or 256, height or 256))
        self.assertEqual(
            sizes,
            {(s, s) for s in (16, 24, 32, 48, 64, 128, 256)})

    def test_spec_bundles_svg_and_sets_exe_icon(self):
        spec = (ROOT / "gyb_gui.spec").read_text(encoding="utf-8")
        self.assertIn('("assets/mailvault-icon-modern-1.svg", "assets")', spec)
        self.assertIn('icon="assets/mailvault.ico"', spec)

    def test_brand_svg_resolves_from_checkout(self):
        try:
            import gyb_ui_theme as ui
        except ImportError:
            raise unittest.SkipTest("PySide6 GUI dependency not installed")
        path = ui._brand_svg_path()
        self.assertIsNotNone(path)
        self.assertEqual(path.name, "mailvault-icon-modern-1.svg")

    def test_brand_icon_renders(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 GUI dependency not installed")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        import gyb_ui_theme as ui
        icon = ui.brand_icon()
        self.assertFalse(icon.isNull())
        self.assertFalse(ui.brand_pixmap(40).isNull())
        self.assertIsNotNone(app)


if __name__ == "__main__":
    unittest.main()
