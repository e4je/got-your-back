"""Single-mailbox cancel task + MailVault branding."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gyb_gui_logic as logic


class CancelAndBrandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 GUI dependency not installed")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def make_window(self, config_dir):
        with patch.dict(os.environ, GYB_GUI_CONFIG_DIR=config_dir):
            from gyb_gui import MainWindow
            return MainWindow()

    def test_brand_and_default_folder(self):
        self.assertEqual(logic.APP_NAME, "MailVault")
        self.assertIn("MailVault-Backup", logic.default_backup_folder("a@b.c"))
        window = self.make_window(tempfile.mkdtemp())
        try:
            self.assertIn("MailVault", window.windowTitle())
            self.assertNotIn("GYB", window.windowTitle())
            self.assertTrue(window.organize_view_check.isChecked())
            self.assertEqual(window.organize_button.text(), "整理已有备份")
            self.assertEqual(window.batch_page.organize_button.text(),
                             "整理已有备份")
        finally:
            window.close()

    def test_cancel_paused_task_clears_state_keeps_eml(self):
        config = tempfile.mkdtemp()
        folder = Path(tempfile.mkdtemp())
        eml = folder / "2026" / "12" / "26" / "abc123.eml"
        eml.parent.mkdir(parents=True)
        eml.write_bytes(b"Subject: hi\r\n\r\nbody")
        state = logic.ExportState(email="he@riniba.top", total=10,
                                  downloaded=3, status="interrupted")
        logic.save_export_state(folder, state)
        self.assertIsNotNone(logic.detect_unfinished(folder, "he@riniba.top"))

        window = self.make_window(config)
        try:
            window.email_edit.setText("he@riniba.top")
            window.folder_edit.setText(str(folder))
            window._check_resume()
            self.assertFalse(window.resume_box.isHidden())
            from PySide6.QtWidgets import QMessageBox
            with patch("gyb_gui.QMessageBox.question",
                       return_value=QMessageBox.Yes):
                window._cancel_task()
            self.assertTrue(window.resume_box.isHidden())
            self.assertFalse(window.backup_button.isHidden())
            self.assertIsNone(logic.load_export_state(folder))
            self.assertTrue(eml.is_file())
            self.assertIn("已取消", window.progress_status.text())
        finally:
            window.close()

        # Reopening the GUI shows no unfinished banner after cancel.
        window = self.make_window(config)
        try:
            window.email_edit.setText("he@riniba.top")
            window.folder_edit.setText(str(folder))
            window._check_resume()
            self.assertTrue(window.resume_box.isHidden())
        finally:
            window.close()

    def test_clear_export_state_logic(self):
        folder = Path(tempfile.mkdtemp())
        logic.save_export_state(folder, logic.ExportState(
            email="a@b.c", status="interrupted"))
        self.assertTrue(logic.clear_export_state(folder))
        self.assertIsNone(logic.load_export_state(folder))
        self.assertFalse(logic.clear_export_state(folder))


    def test_live_pause_then_cancel_preserves_the_right_mailbox(self):
        import sys
        from PySide6.QtWidgets import QMessageBox
        with tempfile.TemporaryDirectory() as tmp:
            folder, other = Path(tmp) / "mail", Path(tmp) / "other"
            folder.mkdir()
            original = folder / "abc.eml"
            original.write_bytes(b"mail")
            logic.save_export_state(other, logic.ExportState(email="other@example.org"))
            window = self.make_window(tmp)
            window.mode_radios[logic.MODE_KEYLESS].setChecked(True)
            window.impersonate_edit.setText("backup@project.iam.gserviceaccount.com")
            window.email_edit.setText("a@example.org")
            window.folder_edit.setText(str(folder))
            command = [sys.executable, "-u", "-c",
                       "import time; print('GYB needs to examine 10 messages'); time.sleep(30)"]
            with patch.object(window, "_core_command", return_value=command), \
                    patch.object(QMessageBox, "warning") as warn, \
                    patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as confirm:
                try:
                    for pause in (True, False):
                        window._start("backup")
                        self.assertTrue(window.process.waitForReadyRead(4000))
                        self.assertFalse(window.folder_edit.isEnabled())
                        self.assertFalse(window.folder_button.isEnabled())
                        self.assertFalse(window.email_edit.isEnabled())
                        self.assertFalse(window.organize_button.isEnabled())
                        self.assertFalse(window.batch_page.organize_button.isEnabled())
                        self.assertFalse(window.cancel_button.isHidden())
                        if pause:
                            window._stop()
                        else:
                            # Even programmatic edits cannot redirect cancellation.
                            window.folder_edit.setText(str(other))
                            window._cancel_task()
                        if window.process:
                            window.process.waitForFinished(3000)
                        self.assertIsNone(window.process)
                        self.assertEqual(window.resume_box.isHidden(), not pause)
                        self.assertEqual(logic.load_export_state(folder) is None, not pause)
                    confirm.assert_called_once()
                    warn.assert_not_called()
                    self.assertEqual(original.read_bytes(), b"mail")
                    self.assertEqual(logic.load_export_state(other).email, "other@example.org")
                    self.assertFalse(window.cancelling)
                finally:
                    window.close()

    def test_foreign_marker_and_clear_errors_never_claim_success(self):
        from PySide6.QtWidgets import QMessageBox
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            logic.save_export_state(folder, logic.ExportState(email="one@example.org"))
            window = self.make_window(tmp)
            try:
                window.folder_edit.setText(tmp)
                window.email_edit.setText("one@example.org")
                window._check_resume()
                with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
                        patch.object(QMessageBox, "warning") as warning:
                    with patch.object(logic, "clear_export_state", return_value=False):
                        window._cancel_task()
                    self.assertFalse(window.resume_box.isHidden())
                    self.assertNotIn("已取消", window.progress_status.text())
                    logic.save_export_state(folder, logic.ExportState(email="two@example.org"))
                    window._cancel_task()
                    self.assertEqual(warning.call_count, 2)
                    self.assertEqual(logic.load_export_state(folder).email, "two@example.org")
            finally:
                window.close()

    def test_count_cannot_cancel_an_existing_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self.make_window(tmp)
            try:
                window.process = Mock()
                window.current_action = "count"
                window._set_running(True)
                with patch("gyb_gui.QMessageBox.question") as confirm:
                    window._cancel_task()
                    confirm.assert_not_called()
                self.assertFalse(window.cancelling)
                self.assertTrue(window.cancel_button.isHidden())
                self.assertFalse(window.resume_cancel_button.isEnabled())
                window._persist_export_state("interrupted", force=True)
                self.assertIsNone(window.export_state)
            finally:
                window.process = None
                window.close()

    def test_batch_cancel_requires_confirmation(self):
        from PySide6.QtWidgets import QMessageBox
        with tempfile.TemporaryDirectory() as tmp:
            window = self.make_window(tmp)
            batch = window.batch
            try:
                batch._busy("batch")
                with patch.object(batch, "_send") as send, \
                        patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]):
                    batch.stop("cancelled")
                    send.assert_not_called()
                    batch.stop("cancelled")
                    send.assert_called_once_with("cancelled")
            finally:
                batch._busy("")
                window.close()


class BatchStopTests(unittest.TestCase):
    def test_cancel_before_login_survives_shutdown_and_reports_errors(self):
        import gyb_batch_core as core
        from gyb_batch import Batch
        for write_error in (True, False):
            with self.subTest(write_error=write_error), tempfile.TemporaryDirectory() as tmp:
                events = []
                session = core.Session(lambda name, **kw: events.append((name, kw)))
                self.addCleanup(session.pool.shutdown)
                settings = logic.GuiSettings(mode=logic.MODE_KEYLESS,
                                             impersonate_service_account="sa@p.iam.gserviceaccount.com")
                session.interrupt("cancelled")
                session.interrupt("paused")
                path = Path(tmp) / "批量导出报告.csv"
                if write_error:
                    path.mkdir()
                with patch.object(session, "login") as login:
                    session.execute(dict(action="batch", settings=settings.to_dict(), root=tmp,
                                         admin="", emails=["a@example.org"], parallel=1, precheck=False))
                    login.assert_not_called()
                self.assertEqual(Batch.load(Path(tmp)).status, "cancelled")
                event, result = events[-1]
                self.assertEqual(event, "end")
                self.assertEqual(result["warning"], write_error)
                self.assertIn("取消", result["message"])
                if write_error:
                    self.assertIn("报告未保存", result["message"])
                else:
                    self.assertIn("a@example.org", path.read_text(encoding="utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
