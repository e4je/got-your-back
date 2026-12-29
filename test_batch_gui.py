"""Offline interactions for the batch page and desktop shell, without the core."""

import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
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

    def test_remove_one_draft_row_confirm_and_disable_while_busy(self):
        from PySide6.QtWidgets import QMessageBox

        page = self.page
        page.add_emails(self.emails)
        self.assertFalse(page.remove_button.isEnabled())
        page.table.selectRow(0)
        self.assertTrue(page.remove_button.isEnabled())
        page.set_busy(True)
        self.assertFalse(page.remove_button.isEnabled())
        self.assertIn("先暂停", page.remove_button.toolTip())
        page.set_busy(False)
        with patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]) as ask:
            page.remove_button.click()
            self.assertEqual(page.model.rowCount(), 2)
            page.remove_button.click()
        for keyword in (self.emails[0], "保留", "整理视图", "增量"):
            self.assertIn(keyword, ask.call_args.args[2])
        self.assertFalse(page.remove_button.isEnabled())
        self.assertEqual(page.values["total"].text(), "1")
        self.assertEqual(page.model.index(0, 0).data(), self.emails[1])
        start = Mock()
        page.start.connect(start)
        page.action.click()
        start.assert_called_once_with(str(self.root), self.emails[1:], 8, True)
        self.assertEqual(list(self.root.iterdir()), [])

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

    def test_terminal_batch_shows_incremental_rerun_button(self):
        page = self.page
        first, second = self.batch.jobs.values()
        for job in (first, second):
            job.status, job.total, job.exported = "completed", 10, 10
        self.batch.status = "completed"
        page.set_batch(self.batch.to_dict())
        self.assertFalse(page.action.isHidden())
        self.assertTrue(page.action.isEnabled())
        self.assertEqual(page.action.text(), "再次增量导出")
        self.assertIn("再次增量导出", page.status.text())
        resume = Mock()
        page.resume.connect(resume)
        page.action.click()
        resume.assert_called_once_with(str(self.root), False)
        # Partial failure is terminal too; cancelled stays "继续导出".
        second.status = "failed"
        self.batch.status = "failed"
        page.set_batch(self.batch.to_dict())
        self.assertEqual(page.action.text(), "再次增量导出")
        self.assertFalse(page.retry_button.isHidden())
        second.status = "queued"
        self.batch.status = "cancelled"
        page.set_batch(self.batch.to_dict())
        self.assertEqual(page.action.text(), "继续导出")

    def test_completed_batch_resume_reruns_incrementally(self):
        first, second = self.batch.jobs.values()
        for job in (first, second):
            job.status, job.total, job.exported, job.added = "completed", 10, 10, 3
            job.sync_mode, job.complete, job.exit_code = "incremental", True, 0
        self.batch.status = "completed"
        self.batch.resume()
        self.assertEqual(self.batch.status, "running")
        self.assertEqual([j.email for j in self.batch.take(100)], self.emails)
        for job in (first, second):
            self.assertIsNone(job.total)
            self.assertEqual((job.added, job.sync_mode, job.complete), (0, "", False))
            self.assertEqual(job.exported, 10)  # kept as local preview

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

    def test_draft_needs_folder_without_rebuilding_queue(self):
        page = self.page
        page.add_emails(list(self.batch.jobs))
        page.set_status("正在核验上次的批次…")
        with patch.object(page.model, "update_rows") as update_rows:
            page.path.setText("   ")
            self.assertFalse(page.action.isEnabled())
            self.assertFalse(page.folder_hint.isHidden())
            self.assertIn("保存目录", page.folder_hint.text())
            page.path.setText("/data/backups")
            self.assertTrue(page.action.isEnabled())
            self.assertTrue(page.folder_hint.isHidden())
            self.assertEqual(page.path.toolTip(), "/data/backups")
            self.assertEqual(page.status.text(), "正在核验上次的批次…")
            update_rows.assert_not_called()

    def test_failure_details_and_progress_tones(self):
        from PySide6.QtCore import Qt

        page = self.page
        first, second = self.batch.jobs.values()
        first.sync_mode = "full"
        first.reason = "无法读取邮箱，请检查授权。"
        first.status = second.status = "failed"
        self.batch.status = "failed"
        page.set_batch(self.batch.to_dict())
        self.assertEqual(page.state.text(), "全部失败")
        self.assertEqual(page.values["failed"].property("state"), "bad")
        self.assertTrue(page.model.index(0, 5).data().startswith(first.reason))
        self.assertIn(first.reason, page.model.index(0, 1).data(Qt.ToolTipRole))
        second.status = "completed"
        page.set_batch(self.batch.to_dict())
        self.assertEqual(page.state.text(), "部分失败")
        self.assertEqual(page.bar.value(), 50)
        first.status = "queued"
        for status, tone in (("paused", "warn"), ("cancelled", "warn"), ("daily_limit", "warn"),
                             ("auth_required", "bad"), ("completed", "ok")):
            with self.subTest(status=status):
                if status == "completed":
                    first.status = "completed"
                self.batch.status = status
                page.set_batch(self.batch.to_dict())
                for widget in (page.state, page.bar, page.percent):
                    self.assertEqual(widget.property("state"), tone)
                self.assertEqual(page.values["failed"].property("state"), "")

    def test_waiting_for_retry_excludes_deferred_jobs(self):
        from PySide6.QtCore import Qt

        page = self.page
        page.set_busy(True)
        self.assertEqual(page.state.text(), "准备中")
        first, second = self.batch.jobs.values()
        self.batch.status = "running"
        first.status, first.retry_at = "retrying", time.time() + 60
        first.reason = "请求超时"
        first.sync_mode = "incremental"
        second.selected = False
        page.set_batch(self.batch.to_dict())
        when = time.strftime("%H:%M:%S", time.localtime(first.retry_at))
        self.assertIn("等待重试", page.state.text())
        self.assertIn(when, page.state.text())
        self.assertEqual(page.bar.property("state"), "warn")
        self.assertEqual(page.values["queued"].text(), "2")
        self.assertEqual(page.model.index(1, 1).data(), "暂不调度")
        self.assertIn(first.reason, page.model.index(0, 1).data(Qt.ToolTipRole))
        details = page.model.index(0, 5).data()
        self.assertLess(details.index(when), details.index("增量"))
        second.selected = True
        second.status = "running"
        page.set_batch(self.batch.to_dict())
        self.assertEqual(page.state.text(), "正在导出")
        self.assertEqual(page.bar.property("state"), "info")

    def test_running_queue_fits_page_and_keeps_scrollbar_below_long_status(self):
        from PySide6.QtWidgets import QScrollArea
        import gyb_ui_theme as ui

        page = self.page
        page.setStyleSheet(ui.QSS)
        page.set_folder("backups")
        batch = Batch(Path("backups"), [f"user{i}@example.org" for i in range(20)])
        batch.resume()
        page.set_busy(True)
        page.set_batch(batch.to_dict())
        page.resize(1056, 700)
        page.show()
        self.app.processEvents()
        self.assertFalse(page.roster_tools.isVisible())
        self.assertFalse(page.browse.isVisible())
        self.assertTrue(page.path.isVisible())
        self.assertEqual(page.table.horizontalScrollBar().maximum(), 0)
        page.resize(800, 600)
        self.app.processEvents()
        scroll = page.findChild(QScrollArea, "pageScroll")
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
        self.assertGreater(page.table.horizontalScrollBar().maximum(), 0)
        viewport = page.table.viewport()
        self.assertGreaterEqual(viewport.visibleRegion().boundingRect().height(),
                                3 * page.table.rowHeight(0))
        page.set_status("已保存到 /" + "x" * 230)
        self.app.processEvents()
        self.assertLess(page.table.geometry().bottom(), page.table.parentWidget().height())
        page.set_busy(False)
        self.assertTrue(page.roster_tools.isVisible())
        self.assertTrue(page.browse.isVisible())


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

    def wait_until(self, condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(condition())

    def cancelled_batch(self):
        root = self.root / "批量导出"
        batch = Batch(root, ["a@example.org", "b@example.org"], 2)
        batch.resume()
        a, b = batch.take(100)
        a.total = a.exported = 19
        b.total, b.exported = 209, 81
        batch.finish(a.email, 0, True, "", 101)
        batch.pause("cancelled", 102)
        batch.save()
        page = self.window.batch_page
        page.set_folder(str(root))
        page.set_batch(batch.to_dict())
        self.assertIn("已取消", page.state.text())
        return page, batch

    def test_accounts_page_running_account_delete_disabled(self):
        from gyb_accounts import AccountRecord
        page = self.window.accounts_page
        record = AccountRecord("a@example.org", self.root / "a@example.org",
                               self.root, "批量导出", 3, 100, 1.0, False, "正常")
        page.set_context(str(self.root), "", "", {"a@example.org"})
        page._on_scanned([record])
        page.table.selectRow(0)
        self.assertFalse(page.delete_button.isEnabled())
        self.assertIn("正在导出", page.delete_button.toolTip())
        page.set_context(str(self.root), "", "", set())
        self.assertTrue(page.delete_button.isEnabled())

    def test_accounts_page_gmail_total_difference_and_failure(self):
        from gyb_accounts import AccountRecord
        page = self.window.accounts_page
        records = [
            AccountRecord("a@example.org", self.root / "a", self.root, "批量导出",
                          100, 100, 1.0, False, "正常"),
            AccountRecord("b@example.org", self.root / "b", self.root, "批量导出",
                          100, 100, 1.0, False, "正常"),
        ]
        page._on_scanned(records)
        self.assertEqual(page.table.item(0, 2).text(), "未查询")
        page._gmail_busy = True
        page._gmail_pending = {"a@example.org", "b@example.org"}
        page._gmail_total = 2
        page.set_gmail_profile("a@example.org", 90, "")
        self.assertEqual(page.table.item(0, 2).text(), "90 封")
        self.assertEqual(page.table.item(0, 4).text(), "-10 封")
        self.assertIn("1 / 2", page.summary.text())
        page.set_gmail_profile("b@example.org", None, "尚未登录，请重新授权。")
        self.assertEqual(page.table.item(1, 2).text(), "查询失败")
        self.assertIn("尚未登录", page.table.item(1, 8).text())
        page.path.setText(str(self.root))
        emitted = []
        page.gmail_differences.connect(lambda root, diffs: emitted.append((root, diffs)))
        page.finish_gmail_refresh("Gmail 封数刷新完成。")
        self.assertEqual(emitted, [(str(self.root), {"a@example.org": -10})])
        self.assertTrue(page.gmail_button.isEnabled())
        self.assertIn("查询时间", page.table.item(0, 2).toolTip())

    def test_single_backup_button_label_reflects_existing_backup(self):
        window = self.window
        folder = self.root / "single"
        folder.mkdir()
        window.email_edit.setText("a@example.org")
        window.folder_edit.setText(str(folder))
        window._check_resume()
        self.assertEqual(window.backup_button.text(), "开始导出")
        (folder / "msg-db.sqlite").write_bytes(b"")
        window._check_resume()
        self.assertFalse(window.backup_button.isHidden())
        self.assertEqual(window.backup_button.text(), "再次增量导出")

    def test_resume_deleted_folder_keeps_only_draft_and_start_entry(self):
        from PySide6.QtWidgets import QMessageBox
        from gyb_batch import STATE_FILENAME

        page, batch = self.cancelled_batch()
        (batch.root / STATE_FILENAME).unlink()
        batch.root.rmdir()
        with patch.object(self.window.batch, "submit") as submit, \
                patch.object(QMessageBox, "warning") as warning:
            page.action.click()
            submit.assert_not_called()
            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[2], page.status.text())
            self.assertIn("不存在", page.state.text())
            self.assertIn("重新选择原目录", page.status.text())
            self.assertNotIn("可继续", page.state.text())
            self.assertFalse(page.report_button.isEnabled())
            self.assertEqual(page.values["completed"].text(), "0")
            self.assertEqual(page.bar.value(), 0)
            self.assertEqual(page.action.text(), "开始导出")
            self.assertTrue(page.action.isEnabled())
            self.assertFalse(batch.root.exists())
            page.action.click()
            submit.assert_called_once_with("batch", root=str(batch.root.resolve()), emails=list(batch.jobs),
                                           parallel=2, precheck=True)

    def test_inspect_missing_state_and_other_directory_never_copies_saved_roster(self):
        from gyb_batch import STATE_FILENAME

        page, batch = self.cancelled_batch()
        (batch.root / STATE_FILENAME).unlink()
        page.set_folder(str(self.root))
        self.window.batch.inspect(page.folder())
        self.assertIn("无批次记录", page.state.text())
        self.assertIn("没有批次状态文件", page.status.text())
        self.assertIn("邮件可能仍在", page.status.text())
        self.assertEqual(page.model.rowCount(), 0)
        self.assertFalse(page.action.isEnabled())
        self.assertEqual(page.action.text(), "开始导出")

    def test_folder_edit_rejects_stale_inspection_before_editing_finished(self):
        page, batch = self.cancelled_batch()
        controller = self.window.batch
        page.table.selectRow(0)
        new_folder = str(self.root / "新目录")
        page.path.setText(new_folder)
        for button in (page.remove_button, page.report_button, page.action):
            self.assertFalse(button.isEnabled())
        page.set_folder(str(batch.root))
        with patch("gyb_batch_controller.threading.Thread"):
            controller.inspect(page.folder())
        page.path.setText(new_folder)
        controller._on_inspected(controller.revision, batch.to_dict(), "", False)
        controller.inspect(page.folder())
        self.assertIn("不存在", page.state.text())
        self.assertEqual(page.model.rowCount(), 0)
        self.assertFalse(page.action.isEnabled())

    def test_deleted_state_keeps_separate_draft_explicit(self):
        from gyb_batch import STATE_FILENAME

        page, batch = self.cancelled_batch()
        page.add_emails(["new@example.org"])
        page.switch.click()
        (batch.root / STATE_FILENAME).unlink()
        self.window.batch.inspect(page.folder())
        self.assertEqual(page.model.rowCount(), 1)
        self.assertEqual(page.model.index(0, 0).data(), "new@example.org")
        self.assertIn("草稿", page.status.text())
        self.assertIn("未合并", page.status.text())

    def test_saved_removal_refused_during_export_and_on_other_window_lock(self):
        from PySide6.QtWidgets import QMessageBox
        from gyb_batch import STATE_FILENAME, batch_lock

        page, batch = self.cancelled_batch()
        path = batch.root / STATE_FILENAME
        original = path.read_bytes()
        page.table.selectRow(0)
        self.window.batch._busy("batch")
        self.assertFalse(page.remove_button.isEnabled())
        self.assertIn("先暂停", page.remove_button.toolTip())
        self.window.batch._busy("")
        with batch_lock(batch.root), patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
                patch.object(QMessageBox, "warning") as warning:
            page.remove_button.click()
            self.wait_until(lambda: not self.window.batch.editing)
            warning.assert_called_once()
            self.assertIn("先暂停", warning.call_args.args[2])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(page.model.rowCount(), 2)
        self.assertTrue(page.remove_button.isEnabled())

    def test_core_detects_deletion_after_submit_and_clears_stale_pill(self):
        from PySide6.QtWidgets import QMessageBox
        from gyb_batch import RECOVERY_HINTS, STATE_FILENAME

        page, batch = self.cancelled_batch()
        self.window.batch._busy("batch")
        (batch.root / STATE_FILENAME).unlink()
        with patch.object(QMessageBox, "warning"):
            self.window.batch._event(dict(event="end", warning=True, authorized=False,
                                          recovery_issue="missing_state",
                                          message=RECOVERY_HINTS["missing_state"][1]))
        self.assertIn("无批次记录", page.state.text())
        self.assertNotIn("可继续", page.state.text())
        self.assertEqual(page.action.text(), "开始导出")

    def test_inspect_requeues_missing_db_and_explains_reset_despite_cancellation(self):
        page, batch = self.cancelled_batch()
        self.window.batch.inspect(page.folder())
        self.wait_until(lambda: page.model.rowCount() == 2)
        self.assertIn("重新核验", page.state.text())
        self.assertIn("已重新排队", page.status.text())
        self.assertIn("原始邮件", page.model.index(0, 5).data())
        self.assertEqual(page.values["queued"].text(), "2")
        self.assertEqual(page.values["completed"].text(), "0")
        self.assertEqual(page.model.index(1, 2).data(), "81 / 209")
        self.assertEqual(page.action.text(), "继续导出")

    def test_deleted_during_inspection_supersedes_a_loaded_checkpoint(self):
        from gyb_batch import STATE_FILENAME

        page, batch = self.cancelled_batch()

        def lose_directory(root):
            (root / STATE_FILENAME).unlink()
            root.rmdir()
            return batch

        with patch.object(Batch, "load", side_effect=lose_directory):
            self.window.batch.inspect(page.folder())
            self.wait_until(lambda: "不存在" in page.state.text())
        self.assertFalse(batch.root.exists())
        self.assertEqual(page.action.text(), "开始导出")
        self.assertFalse(page.report_button.isEnabled())

    def test_saved_removal_updates_progress_report_and_rejoin_preview(self):
        from PySide6.QtWidgets import QMessageBox

        page, batch = self.cancelled_batch()
        email = next(iter(batch.jobs))
        folder = batch.root / email
        folder.mkdir()
        with closing(sqlite3.connect(folder / "msg-db.sqlite")) as db, db:
            db.executescript("""
                CREATE TABLE settings(name, value);
                INSERT INTO settings VALUES ('email_address', 'a@example.org');
                CREATE TABLE messages(message_num PRIMARY KEY);
                CREATE TABLE uids(message_num, uid PRIMARY KEY);
            """)
            for number in range(19):
                db.execute("INSERT INTO messages VALUES (?)", (number,))
                db.execute("INSERT INTO uids VALUES (?,?)", (number, number))
                (folder / f"{number}.eml").write_bytes(b"mail")
        page.table.selectRow(0)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.remove_button.click()
            self.wait_until(lambda: not self.window.batch.editing)
            self.assertEqual(page.values["completed"].text(), "0")
            self.assertEqual(page.values["total"].text(), "1")
            self.assertIn("81 / 209", page.details.text())
            self.assertEqual(page.bar.value(), 38)
            self.assertTrue(page.report_button.isEnabled())
            report = self.root / "导出报告.csv"
            self.window.batch.report(page.folder(), str(report), False)
            self.assertNotIn(email, report.read_text(encoding="utf-8-sig"))
            page.table.selectRow(0)
            page.remove_button.click()
            self.wait_until(lambda: not self.window.batch.editing)
        self.assertIsNone(Batch.load(batch.root))
        self.assertEqual(page.model.rowCount(), 0)
        self.assertEqual(page.bar.value(), 0)
        self.assertFalse(page.action.isEnabled())
        self.assertFalse(page.report_button.isEnabled())
        self.assertIn("清空", page.status.text())
        page.add_emails([email])
        self.wait_until(lambda: "已有备份 19 封" in page.model.index(0, 2).data())
        self.assertIn("增量", page.model.index(0, 5).data())
        self.assertIn("待增量核验", page.details.text())
        self.assertEqual(page.bar.value(), 0)
        self.assertEqual(page.action.text(), "开始导出")
        page.set_history(str(self.root), {email: 999})
        self.assertNotIn("999", page.model.index(0, 2).data())

    def test_first_run_guide_and_single_task_requirements(self):
        window = self.window
        self.assertTrue(window.auth_guide.isVisible())
        self.assertIn("无密钥只读", window.auth_guide.message.text())
        self.assertIn("组织邮箱", window.auth_guide.message.text())
        self.assertFalse(window.count_button.isEnabled())
        self.assertFalse(window.backup_button.isEnabled())
        self.assertTrue(window.organize_button.isEnabled())
        window.guide_button.click()
        self.assertEqual(window.stack.currentIndex(), 1)
        self.assertFalse(window.authorize_button.isEnabled())
        self.assertTrue(window.target_row.isVisible())
        window.edit_target_button.click()
        self.assertIs(window.focusWidget(), window.email_edit)
        window.email_edit.setText("person@")
        self.assertEqual(window.email_hint.property("state"), "warn")
        self.assertFalse(window.count_button.isEnabled())
        window.email_edit.setText("person@example.org")
        self.assertTrue(window.backup_button.isEnabled())
        self.assertEqual(window.auth_target.text(), "person@example.org")
        window.folder_edit.setText("  ")
        self.assertTrue(window.count_button.isEnabled())
        self.assertFalse(window.backup_button.isEnabled())
        self.assertFalse(window.organize_button.isEnabled())
        self.assertIn("保存目录", window.folder_hint.text())
        window._set_running(True)
        window.folder_edit.setText(str(self.root))
        self.assertFalse(window.backup_button.isEnabled())
        self.assertFalse(window.count_button.isEnabled())
        window._set_running(False)
        self.assertTrue(window.backup_button.isEnabled())
        self.assertTrue(window.organize_button.isEnabled())

    def test_keyless_form_works_without_single_mailbox_and_reflects_login(self):
        import gyb_gui_logic as logic
        import gyb_remember as remember

        window = self.window
        window.guide_button.click()
        sa = "backup@project.iam.gserviceaccount.com"
        with patch.object(remember, "supported", return_value=True), \
                patch.object(remember, "login_status", return_value=None) as login:
            window.mode_radios[logic.MODE_KEYLESS].click()
            self.assertEqual(window.auth_pill.text(), "未登录")
            self.assertTrue(window.target_row.isHidden())
            self.assertEqual(window.logout_button.objectName(), "danger")
            login.reset_mock()
            window.impersonate_edit.setText("backup@project")
            self.assertFalse(window.authorize_button.isEnabled())
            self.assertTrue(window.service_email_hint.isVisible())
            window.impersonate_edit.setText(sa)
            self.assertTrue(window.service_email_hint.isHidden())
            self.assertTrue(window.authorize_button.isEnabled())
            login.assert_not_called()
            window.current_action = "authorize"
            window._set_running(True)
            self.assertIn("浏览器", window.auth_status_label.text())
            self.assertFalse(window.authorize_button.isEnabled())
            window.current_action = ""
            window._set_running(False)
            login.return_value = dict(operator_email="admin@example.org",
                                      service_account=sa, project="project")
            window._refresh_auth_status()
            self.assertEqual(window.auth_pill.text(), "已授权")
            self.assertTrue(window.auth_guide.isHidden())
            window.email_edit.setText("other@example.org")
            self.assertEqual(window.auth_pill.text(), "已授权")
            window.impersonate_edit.clear()
            self.assertNotEqual(window.auth_pill.text(), "已授权")
            self.assertFalse(window.reauthorize_button.isEnabled())

    def test_mailbox_and_key_changes_cannot_reuse_previous_success_indicator(self):
        import gyb_gui_logic as logic

        window = self.window
        window.email_edit.setText("one@example.org")
        window.mode_radios[logic.MODE_SERVICE_ACCOUNT].click()
        self.assertFalse(window.authorize_button.isEnabled())
        window.sa_file_edit.setText("service.json")
        self.assertEqual(window.authorize_button.text(), "检查授权")
        self.assertTrue(window.authorize_button.isEnabled())
        window._on_success("count")
        self.assertEqual(window.auth_pill.text(), "已授权")
        for index in (4, 5):
            window._goto_page(index)
            self.assertEqual(window.auth_pill.text(), "需无密钥授权")
            self.assertIn("账号与授权", window.auth_pill.toolTip())
            self.assertEqual(window.auth_banner.property("state"), "ok")
        window._goto_page(0)
        self.assertEqual(window.auth_pill.text(), "已授权")
        self.assertTrue(window.auth_guide.isHidden())
        window.email_edit.setText("two@example.org")
        self.assertNotEqual(window.auth_pill.text(), "已授权")
        window.email_edit.editingFinished.emit()
        self.assertEqual(window.auth_pill.text(), "待检查授权")
        window._on_success("count")
        window.sa_file_edit.setText("second.json")
        window.sa_file_edit.editingFinished.emit()
        self.assertNotEqual(window.auth_pill.text(), "已授权")

    def test_auth_layout_ignores_hidden_login_details(self):
        from PySide6.QtWidgets import QScrollArea
        import gyb_gui_logic as logic

        window = self.window
        window.resize(window.minimumSize())
        window._goto_page(1)
        window.mode_radios[logic.MODE_SERVICE_ACCOUNT].click()
        self.app.processEvents()
        height = window.auth_banner.y()
        window.remember_status_label.setText("a" * 480)
        self.app.processEvents()
        self.assertEqual(window.auth_banner.y(), height)
        window.mode_radios[logic.MODE_KEYLESS].click()
        window.remember_status_label.setText("a" * 480)
        self.app.processEvents()
        scroll = window.stack.currentWidget().findChild(QScrollArea, "pageScroll")
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
        self.assertGreater(window.auth_banner.y(), height)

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

    def test_sync_and_adaptive_quota_display_during_retry(self):
        from PySide6.QtWidgets import QScrollArea
        import gyb_gui_logic as logic

        window = self.window
        window.resize(window.minimumSize())
        self.assertTrue(window.adaptive_quota_check.isChecked())
        window.adaptive_quota_check.click()
        window.quota_target_spin.setValue(65)
        window._save_settings(show_message=True)
        saved = logic.load_settings(self.root)
        self.assertFalse(saved.adaptive_quota)
        self.assertIn("--no-adaptive-quota", logic.build_core_args(saved, "backup", self.root))
        self.assertIn("固定目标 65%", window.quota_used_label.text())
        window._handle_line('GYB-STATUS {"type":"quota","state":"ok","target_percent":60,'
                            '"target_limit":3600,"adaptive":true,"total_calls":1}')
        window._handle_line('GYB-STATUS {"type":"retry","wait_seconds":20}')
        deadline = window.wait_deadline
        window._handle_line('GYB-STATUS {"type":"sync","mode":"incremental","added":0}')
        self.app.processEvents()
        self.assertEqual(window.wait_deadline, deadline)
        self.assertIn("自适应目标 60%", window.quota_used_label.text())
        self.assertEqual(window.sync_label.text(), "增量同步 · 新增 0 封")
        scroll = window.stack.currentWidget().findChild(QScrollArea, "pageScroll")
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)

    def test_quota_and_progress_during_export_pause_and_failure(self):
        from PySide6.QtWidgets import QScrollArea
        import gyb_gui_logic as logic

        window = self.window
        window.resize(window.minimumSize())
        self.assertNotIn("已用", window.quota_used_label.text())
        self.assertEqual(window.quota_values["remaining"].text(), "—")
        window.email_edit.setText("one@example.org")
        window.folder_edit.setText(str(self.root))
        window.current_action = "backup"
        window.progress = logic.Progress(phase="backup", total=1267890, to_backup=1267890,
                                         backed_up=1000000, sync_mode="full", added=1000000)
        window._update_progress_ui()
        now = time.time()
        window.rate_samples = [(now - 60, 0), (now, 80)]
        for percent, tone in ((50, "ok"), (75, "warn"), (99.9, "bad"), (100, "bad")):
            used = round(6000 * percent / 100)
            window.progress.quota = logic.QuotaStatus(
                state="ok", percent=percent, used_window=used, remaining_units=6000 - used,
                remaining_messages=(6000 - used) // 60, total_units=1234567890)
            window._update_quota_ui()
            self.assertEqual(window.quota_bar.property("state"), tone)
            self.assertEqual(window.quota_values["remaining"].property("state"), tone)
            if percent == 99.9:
                self.assertIn("99.9%", window.quota_used_label.text())
                self.assertIn("接近上限", window.quota_used_label.text())
        self.assertIn("已达上限", window.quota_used_label.text())
        self.assertEqual(window.quota_values["remaining"].text(), "0")
        self.assertEqual(window.quota_values["rate"].text(), "80")
        self.assertNotEqual(window.quota_values["eta"].text(), "—")
        window.stopping = True
        window._on_finished(1, None)
        self.assertIn("已暂停", window.resume_label.text())
        self.assertEqual(window.progress_bar.property("state"), "warn")
        self.assertEqual(window.quota_values["rate"].text(), "—")
        self.assertEqual(window.quota_values["eta"].text(), "—")
        self.assertIn("上次记录", window.quota_used_label.text())
        state = logic.ExportState(email="one@example.org", total=100, downloaded=42,
                                  failed=3, status="failed")
        logic.save_export_state(self.root, state)
        window._check_resume()
        self.assertIn("失败", window.resume_label.text())
        self.assertIn("3 封待重试", window.progress_status.text())
        for widget in (window.resume_box, window.progress_bar, window.progress_percent):
            self.assertEqual(widget.property("state"), "bad")
        self.assertEqual(window.progress_bar.value(), 42)
        self.app.processEvents()
        scroll = window.stack.currentWidget().findChild(QScrollArea, "pageScroll")
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)

    def test_zero_message_sync_completes_without_pending_total(self):
        from PySide6.QtWidgets import QMessageBox

        window = self.window
        window.current_action = "backup"
        window.folder_edit.setText(str(self.root))
        window._handle_line('GYB-STATUS {"type":"sync","mode":"full","total":0,"added":0}')
        window._handle_line('GYB-STATUS {"type":"quota","state":"complete"}')
        with patch.object(QMessageBox, "information") as info:
            window._on_finished(0, None)
        info.assert_called_once()
        self.assertIn("全量同步 · 新增 0 封", window.progress_status.text())
        self.assertNotIn("总数待统计", window.progress_status.text())
        self.assertEqual(window.progress_bar.value(), 100)
        self.assertEqual(window.progress_bar.property("state"), "ok")
        self.assertEqual(window.stat_values["total"].text(), "0")
        self.assertEqual(window.stat_values["backed"].text(), "0")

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

    def test_split_utf8_and_credentials_are_handled_before_logging(self):
        window = self.window
        output = "登录成功\nAuthorization: Bearer private-credential\n".encode()
        process = Mock()
        process.readAllStandardOutput.side_effect = [output[:2], output[2:-5], output[-5:]]
        with patch.object(window, "process", process):
            for _ in range(3):
                window._on_output()
        for log in (window.full_output, window.log_view.toPlainText()):
            self.assertIn("登录成功", log)
            self.assertNotIn("private-", log)
            self.assertNotIn("Bearer", log)

    def test_batch_auth_expiry_and_service_account_binding(self):
        from PySide6.QtWidgets import QMessageBox
        import gyb_gui_logic as logic
        import gyb_remember as remember
        window = self.window
        sa = "backup@project.iam.gserviceaccount.com"
        window.mode_radios[logic.MODE_KEYLESS].setChecked(True)
        record = {"operator_email": "admin@example.com", "service_account": sa, "project": "project"}
        with patch.object(remember, "login_status", return_value=record), \
                patch.object(remember, "supported", return_value=True), \
                patch.object(QMessageBox, "warning"):
            window.impersonate_edit.setText(sa)
            window._refresh_auth_status()
            self.assertEqual(window.auth_pill.text(), "已授权")
            window.authorized = True
            window.impersonate_edit.setText("other@project.iam.gserviceaccount.com")
            window.impersonate_edit.editingFinished.emit()
            self.assertNotEqual(window.auth_pill.text(), "已授权")
            window.impersonate_edit.setText(sa)
            window.batch._busy("directory")
            window.batch._event(dict(event="end", message="登录失效", warning=True,
                                     authorized=False, login_required=True))
            self.assertEqual(window.stack.currentIndex(), 1)
            self.assertNotEqual(window.auth_pill.text(), "已授权")
