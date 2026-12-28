"""Chinese core output must reach the GUI log as UTF-8, not cp936 mojibake."""

import codecs
import io
import sys
import unittest
from unittest.mock import patch

import gyb


class EncodingTests(unittest.TestCase):
    def test_configure_utf8_stdio_overrides_cp936(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp936")
        with patch.object(sys, "stdout", stream), \
                patch.object(sys, "stderr", stream):
            gyb.configure_utf8_stdio()
            print("已使用记住的登录（he@riniba.top），无需重新授权。")
            stream.flush()
        text = raw.getvalue().decode("utf-8")
        self.assertIn("已使用记住的登录", text)

    def test_incremental_decoder_split_multibyte(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        data = "授权失败：缺少权限".encode("utf-8")
        out = decoder.decode(data[:5]) + decoder.decode(data[5:])
        self.assertEqual(out, "授权失败：缺少权限")

    def test_core_environment_forces_utf8(self):
        try:
            from gyb_gui import MainWindow  # noqa: F401
        except ImportError:
            self.skipTest("PySide6 GUI dependency not installed")
        import inspect
        import gyb_gui
        source = inspect.getsource(gyb_gui.MainWindow.core_environment)
        self.assertIn('"PYTHONUTF8", "1"', source)
        self.assertIn('"PYTHONIOENCODING", "utf-8"', source)


if __name__ == "__main__":
    unittest.main()
