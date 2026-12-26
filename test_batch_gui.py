"""Offline interactions for the batch page and desktop shell, without the core."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gyb_batch import Batch


class GuiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 GUI dependency not installed")
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            cls.app = QApplication.instance() or QApplication([])


class BatchPageTests(GuiTestCase):
    def setUp(self):
        from gyb_batch_gui import BatchPage
        self.page = BatchPage()
        self.addCleanup(self.page.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.page.set_folder(str(self.root))
        self.emails = ["a@example.org", "b@example.org"]
        self.batch = Batch(self.root, self.emails)

    def test_directory_csv_paste_merge_and_start(self):
        page = self.page
        page.add_emails(self.emails[:1])
        path = self.root / "邮箱.csv"
        path.write_text("姓名,邮箱\n一,A@example.org\n二,b@example.org\n", encoding="utf-8-sig")
        with patch("gyb_batch_gui.QFileDialog.getOpenFileName", return_value=(str(path), "")):
            page.import_button.click()
        page._read("b@example.org\nc@example.org")
        self.assertEqual(page.model.rowCount(), 3)
        self.assertEqual((page.parallel.minimum(), page.parallel.maximum()), (1, 20))
        start = Mock()
        page.start.connect(start)
        page.action.click()
        start.assert_called_once_with(str(self.root), self.emails + ["c@example.org"], 8, True)

    def test_directory_change_keeps_draft_separate_from_saved_batch(self):
        page = self.page
        page.add_emails(["c@example.org"])
        page.parallel.setValue(3)
        page.precheck.setChecked(False)
        page.folder_changed.connect(lambda path: page.set_batch(self.batch.to_dict()))
        page.path.setText(str(self.root / "alternate"))
        page.path.editingFinished.emit()
        self.assertEqual(page.model.rowCount(), 1)
        self.assertEqual(page.action.text(), "开始导出")
        page.switch.click()
        self.assertEqual(page.model.rowCount(), 2)
        self.assertEqual(page.action.text(), "继续导出")
        self.assertEqual(page.parallel.value(), 8)
        page.switch.click()
        self.assertEqual(page.parallel.value(), 3)
        self.assertFalse(page.precheck.isChecked())

    def test_auth_pause_cancel_and_selective_retry(self):
        page = self.page
        page.set_busy(True)
        self.batch.resume()
        page.set_batch(self.batch.to_dict())
        self.assertFalse(page.path.isEnabled())
        self.assertFalse(page.import_button.isEnabled())
        pause, cancel, reauth, resume = Mock(), Mock(), Mock(), Mock()
        page.pause.connect(pause)
        page.cancel.connect(cancel)
        page.reauth.connect(reauth)
        page.resume.connect(resume)
        page.action.click()
        page.cancel_button.click()
        pause.assert_called_once_with()
        cancel.assert_called_once_with()
        self.batch.pause("auth_required")
        page.set_batch(self.batch.to_dict())
        page.set_busy(False)
        page.action.click()
        reauth.assert_called_once_with()
        self.batch.pause("paused")
        self.batch.jobs[self.emails[1]].status = "failed"
        page.set_batch(self.batch.to_dict())
        page.retry_button.click()
        resume.assert_called_once_with(str(self.root), True)
        self.assertTrue(page.failures.isEnabled())
        self.assertEqual(page.values["failed"].text(), "1")

    def test_progress_unknown_and_reconciled_totals(self):
        page = self.page
        first, second = self.batch.jobs.values()
        first.status, first.total, first.exported = "completed", 500, 500
        second.precheck_error = "权限不足"
        page.set_batch(self.batch.to_dict())
        self.assertEqual(page.bar.value(), 50)
        self.assertIn("预检失败", page.model.index(1, 5).data())
        second.total, second.exported = 500, 500
        page.set_batch(self.batch.to_dict())
        self.assertLess(page.bar.value(), 100)
        second.status = "completed"
        self.batch.status = "completed"
        page.set_batch(self.batch.to_dict())
        self.assertEqual(page.bar.value(), 100)
        page.set_batch(None)
        self.assertFalse(page.report_button.isEnabled())
        self.assertEqual(page.model.rowCount(), 0)


class MainWindowTests(GuiTestCase):
    def setUp(self):
        import gyb_gui as gui

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with patch.object(gui.logic, "app_config_dir", return_value=self.root), \
                patch.object(gui.MainWindow, "_stage_credentials"), \
                patch.object(gui.BatchController, "inspect"):
            self.window = gui.MainWindow()
        self.addCleanup(self.window.close)
        self.window.setStyleSheet(gui.QSS)
        self.window.show()
        self.app.processEvents()

    def test_grouped_navigation_and_page_widths(self):
        from PySide6.QtWidgets import QScrollArea

        window = self.window
        self.assertEqual((window.width(), window.height()), (1280, 800))
        self.assertEqual((window.minimumWidth(), window.minimumHeight()), (1024, 700))
        window.config_dir_label.setText("/data/" + "x" * 180)
        for size in (window.size(), window.minimumSize()):
            window.resize(size)
            for index, title in ((0, "邮件导出"), (4, "组织邮箱"), (5, "批量导出"),
                                 (1, "账号与授权"), (2, "设置"), (3, "运行日志")):
                with self.subTest(size=size, page=title):
                    window.nav_group.button(index).click()
                    self.app.processEvents()
                    self.assertEqual(window.stack.currentIndex(), index)
                    self.assertEqual(window.page_title.text(), title)
                    scroll = window.stack.currentWidget().findChild(QScrollArea, "pageScroll")
                    self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)

    def test_empty_state_navigation_and_directory_transfer(self):
        from PySide6.QtWidgets import QPushButton

        window = self.window
        window.stack.setCurrentIndex(5)
        self.assertEqual(window.nav_group.checkedId(), 5)
        window.batch_page.empty.findChild(QPushButton).click()
        self.assertEqual(window.nav_group.checkedId(), 4)
        directory = window.directory_page
        directory.set_users([{"email": "one@example.org"}])
        directory._select("all")
        directory.search.setText("no match")
        self.assertTrue(directory.no_results.isVisible())
        directory.no_results.findChild(QPushButton).click()
        self.assertTrue(directory.table.isVisible())
        directory.send.click()
        self.assertEqual(window.page_title.text(), "批量导出")
        self.assertEqual(window.batch_page.values["total"].text(), "1")

    def test_dismissed_resume_does_not_start_another_mailbox(self):
        import gyb_gui_logic as logic

        window = self.window
        state = logic.ExportState(email="one@example.org", total=100, downloaded=25,
                                  status="interrupted")
        logic.save_export_state(self.root, state)
        window.folder_edit.setText(str(self.root))
        window.email_edit.setText(state.email)
        window.email_edit.editingFinished.emit()
        self.assertTrue(window.resume_box.isVisible())
        self.assertEqual(window.progress_bar.value(), 25)
        window.email_edit.setText("two@example.org")
        window.email_edit.editingFinished.emit()
        with patch.object(window, "_start") as start:
            window.resume_button.click()
            start.assert_not_called()
        self.assertTrue(window.backup_button.isVisible())
        self.assertEqual(window.progress_bar.value(), 0)

    def test_log_reading_position_survives_block_eviction(self):
        window = self.window
        window._goto_page(3)
        view = window.log_view
        view.setMaximumBlockCount(200)
        window._log("\n".join(f"line {i}" for i in range(200)))
        self.app.processEvents()
        bar = view.verticalScrollBar()
        window.auto_scroll.setChecked(False)
        bar.setValue(40)
        first = view.firstVisibleBlock().text()
        window._log("new line")
        self.assertEqual(view.firstVisibleBlock().text(), first)
        window.auto_scroll.setChecked(True)
        self.assertEqual(bar.value(), bar.maximum())
