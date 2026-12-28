"""Offline coverage for mailbox sync telemetry and batch recovery."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import gyb_batch_worker as worker
import gyb_gui_logic as logic
from gyb_batch import Batch, Job
from test_batch_gui import GuiTestCase


EMAIL = "a@example.org"


class BatchSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.batch = Batch(self.root, [EMAIL])

    def test_worker_only_sends_typed_counts_and_quota(self):
        def run(args, *, backup_service, backup_progress, backup_status):
            backup_status({"type": "sync", "mode": "incremental", "added": 2,
                           "failed": 1, "detail": "private"})
            backup_progress(8, 7, 120, False)
            backup_status({"type": "quota", "target_percent": 70,
                           "adaptive": True, "reason": "private"})
            backup_status({"type": "sync", "mode": "full", "added": True, "failed": 0})
            backup_status({"type": "sync", "mode": "full", "added": 1, "failed": -1})
            backup_status({"type": "sync", "mode": "private", "added": 1, "failed": 0})
            backup_status({"type": "quota", "target_percent": 101, "adaptive": False})
            backup_status({"type": "quota", "target_percent": 2, "adaptive": "yes"})
            backup_status({"type": "retry", "reason": "private"})
            backup_status({"type": "organize", "ok": True, "copied": 2, "missing": 0,
                           "exception": "private"})
            backup_status({"type": "organize", "ok": True, "copied": "private", "missing": 0})
            raise SystemExit(20)

        pipe = MagicMock()
        with patch.object(worker.threading, "Thread"), patch.object(worker, "api_service"), \
                patch.object(worker.gyb, "options", None, create=True), \
                patch.object(worker.gyb, "main", run), self.assertRaises(SystemExit):
            worker.run_mailbox(pipe, ["--email", EMAIL])
        self.assertEqual([call.args[0] for call in pipe.send.call_args_list], [
            ("sync", "incremental", 2, 1), ("progress", 8, 7, 120, False),
            ("quota", 70, True), ("organize", True, 2, 0), ("result", 20, worker.failure(20)[1]),
        ])
        self.assertEqual(worker.failure(23)[0], worker.AUTH_REQUIRED)
        self.assertNotEqual(worker.DISK_FULL, 23)

    def poll(self, job, events):
        with patch.object(worker.multiprocessing, "get_context") as context:
            pipe = Mock()
            context.return_value.Pipe.return_value = pipe, Mock()
            mailbox = worker.MailboxWorker(job, [], None, None)
            mailbox.process.exitcode = 0
            pipe.poll.side_effect = [True] * len(events) + [False]
            pipe.recv.side_effect = events
            return mailbox.poll()

    def test_additions_carry_over_retries_and_failures_clear_after_success(self):
        self.batch.resume()
        job, = self.batch.take(100)
        outcome = self.poll(job, [
            ("sync", "incremental", 1, 0), ("sync", "incremental", 2, 1),
            ("quota", 72, True), ("progress", 20, 19, 120, False),
            ("result", 20, "部分邮件未能导出"),
        ])
        self.batch.finish(EMAIL, *outcome, 104)
        self.assertEqual((job.added, job.failed, job.status), (2, 1, "retrying"))
        self.batch.save()
        batch = Batch.load(self.root)
        job = batch.jobs[EMAIL]
        self.assertEqual((job.added, job.target_percent, job.adaptive), (2, 72, True))
        batch.resume()
        job, = batch.take(job.retry_at)
        self.assertEqual(job.target_percent, 0)
        outcome = self.poll(job, [
            ("sync", "incremental", 0, 0), ("sync", "incremental", 1, 0),
            ("quota", 80, False), ("progress", 20, 20, 124, True), ("result", 0, ""),
        ])
        batch.finish(EMAIL, *outcome, 180)
        self.assertEqual((job.added, job.failed, job.status), (3, 0, "completed"))
        self.assertEqual((job.target_percent, job.adaptive), (80, False))

    def test_core_quota_window_reaches_job_and_is_reset_on_retry(self):
        limiter = worker.gyb.QuotaLimiter("custom", 8100, 77, emit=lambda _: None)
        limiter.acquire(101)

        def run(args, *, backup_service, backup_progress, backup_status):
            backup_status(dict(limiter.snapshot(), reason="private"))

        pipe = MagicMock()
        with patch.object(worker.threading, "Thread"), patch.object(worker, "api_service"), \
                patch.object(worker.gyb, "options", None, create=True), \
                patch.object(worker.gyb, "main", run):
            worker.run_mailbox(pipe, ["--email", EMAIL])
        events = [call.args[0] for call in pipe.send.call_args_list]
        self.assertEqual(events[0], ("quota", 77, True, 8100, 7999))
        self.batch.resume()
        job, = self.batch.take(100)
        self.poll(job, events)
        self.assertEqual((job.limit, job.remaining_units), (8100, 7999))
        self.batch.save()
        batch = Batch.load(self.root)
        batch.resume()
        job, = batch.take(105)
        self.assertEqual((job.limit, job.remaining_units, job.target_percent), (None, None, 0))

    def test_batch_quota_uses_only_reported_running_windows(self):
        settings = logic.GuiSettings(quota_profile="legacy", quota_target_percent=68,
                                     adaptive_quota=False)
        jobs = [dict(status="running"), dict(status="running"),
                dict(status="completed", limit=15000, remaining_units=12000)]
        summary, usage = logic.batch_quota_text(settings, jobs)
        self.assertIn("配置值 · 旧项目 · 每邮箱上限 15,000 单位/分钟", summary)
        self.assertIn("目标利用率 68% · 自适应关", summary)
        self.assertIn("等待上报", usage)
        self.assertNotIn("合计", usage)
        jobs[0].update(limit=15000, remaining_units=0, target_percent=61, adaptive=True)
        summary, usage = logic.batch_quota_text(settings, jobs)
        self.assertIn("已上报 1 箱", summary)
        self.assertIn("运行中 2 箱 · 仅已上报邮箱合计剩余 0 单位/分钟", usage)
        jobs[1].update(limit=15000, remaining_units=3456, target_percent=72, adaptive=True)
        jobs[0]["remaining_units"] = 100
        summary, usage = logic.batch_quota_text(settings, jobs)
        self.assertIn("目标利用率 61%–72% · 自适应开", summary)
        self.assertIn("运行中 2 箱 · 合计剩余 3,556 单位/分钟", usage)

    def test_failed_messages_prevent_false_completion_and_reach_csv(self):
        self.batch.resume()
        job, = self.batch.take(100)
        job.total = job.exported = 10
        job.sync_mode, job.added, job.failed = "full", 3, 1
        job.retries = 3
        self.batch.finish(EMAIL, 0, True, "", 101)
        self.assertEqual(job.status, "failed")
        path = self.root / "failed.csv"
        self.batch.report(path, failed_only=True)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            row, = csv.DictReader(stream)
        self.assertEqual((row["同步方式"], row["本批新增（封）"], row["失败封数"]),
                         ("全量", "3", "1"))

    def test_legacy_state_and_invalid_new_fields(self):
        path = self.batch.save()
        data = self.batch.to_dict()
        job = data["jobs"][EMAIL]
        for key in ("sync_mode", "added", "failed", "target_percent", "adaptive",
                    "limit", "remaining_units"):
            del job[key]
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(Batch.load(self.root).jobs[EMAIL], Job(EMAIL))
        for key, invalid in (("sync_mode", "other"), ("added", -1), ("failed", True),
                             ("target_percent", 101), ("adaptive", 1)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                Job.restore(EMAIL, {**job, key: invalid})
        for limit, remaining in ((None, 1), (100, None), (1, True), (0, 0), (50, 51), (50, -1)):
            with self.subTest(limit=limit, remaining=remaining), self.assertRaises(ValueError):
                Job.restore(EMAIL, dict(job, limit=limit, remaining_units=remaining))


class BatchSyncGuiTests(GuiTestCase):
    def test_independent_status_and_new_batch_in_same_folder(self):
        from gyb_batch_gui import BatchPage

        page = BatchPage()
        self.addCleanup(page.close)
        with tempfile.TemporaryDirectory() as folder:
            page.set_folder(folder)
            batch = Batch(Path(folder), [EMAIL, "b@example.org"])
            batch.resume()
            a, b = batch.take(100)
            a.sync_mode, a.target_percent, a.adaptive = "incremental", 75, True
            b.sync_mode, b.target_percent, b.added, b.failed = "full", 80, 3, 1
            page.set_batch(batch.to_dict())
            self.assertIn("增量 · 新增 0 封，失败 0 封 · 自适应 75%", page.model.index(0, 5).data())
            self.assertIn("全量 · 新增 3 封，失败 1 封 · 固定 80%", page.model.index(1, 5).data())
            self.assertIn("本批新增 3 封", page.details.text())
            for job in (a, b):
                job.total = job.exported = 10
                job.failed = 0
                batch.finish(job.email, 0, True, "", 102)
            page.set_batch(batch.to_dict())
            page.add_emails(list(batch.jobs))
            new, resume = Mock(), Mock()
            page.start.connect(new)
            page.resume.connect(resume)
            page.action.click()
            new.assert_called_once_with(folder, list(batch.jobs), 8, True)
            resume.assert_not_called()
