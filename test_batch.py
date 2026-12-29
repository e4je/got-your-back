"""Offline tests for scheduler decisions, crash recovery and batch reports."""

import csv
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from gyb_batch import (
    AVERAGE_BYTES, RESERVE_BYTES, RETRY_DELAYS, STATE_FILENAME, Batch, batch_lock, mailbox_folder,
)


class BatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a, self.b, self.c = ("a@example.com", "b@example.com", "c@example.com")

    def backup(self, email, count=1, owner=None):
        folder = mailbox_folder(self.root, email)
        folder.mkdir()
        with closing(sqlite3.connect(folder / "msg-db.sqlite")) as conn:
            conn.executescript("""
                CREATE TABLE settings(name, value);
                CREATE TABLE messages(message_num PRIMARY KEY);
                CREATE TABLE uids(message_num, uid PRIMARY KEY);
            """)
            conn.execute("INSERT INTO settings VALUES ('email_address',?)", (owner or email,))
            for num in range(count):
                conn.execute("INSERT INTO messages VALUES (?)", (num,))
                conn.execute("INSERT INTO uids VALUES (?,?)", (num, str(num)))
            conn.commit()
        for num in range(count):
            (folder / f"{num}.eml").write_bytes(b"x")

    def test_parallel_limits_and_reuse_free_slots(self):
        emails = [f"member{i}@example.com" for i in range(30)]
        self.assertEqual(Batch(self.root, emails).parallel, 8)
        for parallel, expected in ((8, 8), (40, 20), (0, 1)):
            with self.subTest(parallel=parallel):
                batch = Batch(self.root, emails, parallel)
                batch.resume()
                first = batch.take(100)
                self.assertEqual(len(first), expected)
                self.assertEqual(batch.take(101), [])
                first[0].total = 0
                batch.finish(first[0].email, 0, True, "", 102)
                self.assertEqual(len(batch.take(103)), 1)
                self.assertEqual(sum(j.status == "running" for j in batch.jobs.values()),
                                 expected)

    def test_sort_known_totals_before_failed_precheck(self):
        batch = Batch(self.root, [self.a, self.a.upper(), self.b, self.c])
        batch.jobs[self.a].precheck_error = "封数未知"
        batch.jobs[self.b].total = 0
        batch.jobs[self.c].total = 200
        batch.resume()
        self.assertEqual([job.email for job in batch.take(100)], [self.c, self.b, self.a])

    def test_zero_exit_requires_event_and_actual_counts(self):
        for code, event, total, exported in (
                (20, True, 1, 1), (0, False, 1, 1), (0, True, None, 0),
                (0, True, 2, 1), (0, True, 1, 2)):
            with self.subTest(code=code, event=event, total=total, exported=exported):
                batch = Batch(self.root, [self.a])
                batch.resume()
                job, = batch.take(100)
                job.total, job.exported = total, exported
                batch.finish(self.a, code, event, "", 110)
                self.assertEqual(job.status, "retrying")
                self.assertTrue(job.reason)

    def test_retries_survive_restart_and_stop_after_third_retry(self):
        batch = Batch(self.root, [self.a])
        batch.resume()
        now = 100
        self.assertEqual(RETRY_DELAYS, (60, 300, 900))
        for round_number, delay in enumerate(RETRY_DELAYS, 1):
            job, = batch.take(now)
            now += 10
            batch.finish(self.a, 20, False, "网络故障", now)
            self.assertEqual(job.retry_at, now + delay)
            self.assertEqual(job.retries, round_number)
            self.assertFalse(batch.finished)
            batch.save()
            batch = Batch.load(self.root)
            batch.resume()
            now += delay
            self.assertEqual(batch.take(now - 1), [])
        job, = batch.take(now)
        batch.finish(self.a, 20, False, "网络故障", now + 10)
        self.assertTrue(batch.finished)
        self.assertEqual((batch.status, job.status), ("failed", "failed"))
        self.assertEqual(job.elapsed, 40)
        self.assertEqual(batch.take(now + 86400), [])

    def test_daily_limit_pauses_peers_without_retry(self):
        batch = Batch(self.root, [self.a, self.b, self.c], parallel=2)
        batch.resume()
        a, b = batch.take(100)
        b.exported = 50
        batch.finish(self.a, 21, False, "", 120)
        batch.finish(self.b, 0, True, "", 122)  # Worker exited during stop.
        self.assertEqual(batch.status, "daily_limit")
        self.assertEqual(batch.take(100000), [])
        self.assertTrue(all(job.status == "queued" and job.retries == 0
                            for job in batch.jobs.values()))
        self.assertEqual(b.elapsed, 20)
        self.assertIn("配额", a.reason)
        batch.save()
        restored = Batch.load(self.root)
        self.assertEqual(restored.status, "daily_limit")
        self.assertEqual(restored.jobs[self.b].exported, 50)
        restored.resume()
        self.assertEqual(len(restored.take(100000)), 2)

    def test_only_failed_is_preserved_across_auth_pause_and_cancel(self):
        batch = Batch(self.root, [self.a, self.b])
        batch.jobs[self.a].status = "failed"
        batch.jobs[self.a].retries = 3
        batch.resume(failed_only=True)
        for status in ("auth_required", "paused", "cancelled"):
            job, = batch.take(100)
            self.assertEqual((job.email, job.retries), (self.a, 0))
            batch.pause(status, 101)
            batch.save()
            batch = Batch.load(self.root)
            self.assertEqual(batch.status, status)
            batch.resume()
        job, = batch.take(200)
        job.total = 0
        batch.finish(self.a, 0, True, "", 201)
        self.assertTrue(batch.finished)
        self.assertEqual(batch.status, "paused")
        batch.resume()
        self.assertEqual([j.email for j in batch.take(202)], [self.b])

    def test_terminal_batch_resume_reruns_all_incrementally(self):
        batch = Batch(self.root, [self.a, self.b])
        for job in batch.jobs.values():
            job.status, job.total, job.exported, job.added = "completed", 10, 10, 3
            job.sync_mode, job.complete, job.exit_code = "incremental", True, 0
        batch.status = "completed"
        batch.resume()
        self.assertEqual(batch.status, "running")
        self.assertEqual([j.email for j in batch.take(100)], [self.a, self.b])
        for job in batch.jobs.values():
            self.assertIsNone(job.total)
            self.assertEqual((job.added, job.sync_mode, job.complete), (0, "", False))
            self.assertEqual(job.exported, 10)

    def test_gmail_difference_marks_completed_pending_incremental(self):
        batch = Batch(self.root, [self.a, self.b])
        batch.resume()
        for job in batch.take(100):
            job.total = job.exported = 1
            batch.finish(job.email, 0, True, "", 101)
        self.backup(self.a)
        self.backup(self.b)
        batch.save()
        marked = Batch.mark_pending_incremental(self.root, {self.a: 6835, self.b: -2})
        self.assertEqual(marked.status, "pending")
        self.assertEqual(marked.jobs[self.a].status, "pending")
        self.assertEqual(marked.jobs[self.a].pending_diff, 6835)
        # Reconciliation evidence is preserved, not reset.
        self.assertEqual((marked.jobs[self.a].exported, marked.jobs[self.a].total,
                          marked.jobs[self.a].complete), (1, 1, True))
        self.assertEqual(marked.jobs[self.b].status, "completed")
        # Persisted across reload, and resume runs only the pending mailbox.
        restored = Batch.load(self.root)
        self.assertEqual(restored.status, "pending")
        restored.resume()
        self.assertEqual([j.email for j in restored.take(200)], [self.a])
        job = restored.jobs[self.a]
        job.total = job.exported = 6836
        restored.finish(self.a, 0, True, "", 201)
        self.assertEqual(restored.jobs[self.a].status, "completed")
        self.assertTrue(restored.finished)
        # A later non-positive difference clears a pending mark.
        Batch.mark_pending_incremental(self.root, {self.a: 5})
        cleared = Batch.mark_pending_incremental(self.root, {self.a: 0})
        self.assertEqual(cleared.jobs[self.a].status, "completed")

    def test_atomic_replace_and_failed_save_keeps_prior_batch(self):
        self.assertIsNone(Batch.load(self.root))
        batch = Batch(self.root, [self.a])
        batch.resume()
        job, = batch.take(100)
        job.exported = 1
        events = []
        fsync, replace = os.fsync, os.replace

        def sync_file(fd):
            events.append("fsync")
            fsync(fd)

        def swap(src, dest):
            self.assertEqual(Path(src).parent, self.root)
            events.append("replace")
            replace(src, dest)

        with patch("gyb_batch.os.fsync", sync_file), patch("gyb_batch.os.replace", swap):
            path = batch.save()
        self.assertEqual(path, self.root / STATE_FILENAME)
        self.assertEqual(events[:2], ["fsync", "replace"])
        job.exported = 2
        with patch("gyb_batch.os.replace", side_effect=OSError("simulated disk failure")):
            with self.assertRaises(OSError):
                batch.save()
        self.assertEqual(list(self.root.iterdir()), [path])
        restored = Batch.load(self.root)
        self.assertEqual(restored.status, "paused")
        self.assertEqual(restored.jobs[self.a].status, "queued")
        self.assertEqual(restored.jobs[self.a].exported, 1)

    def test_remove_from_cancelled_batch_keeps_files_and_resumes_only_remaining_jobs(self):
        self.backup(self.a, 19)
        view = self.root / "整理视图" / self.a / "邮件.eml"
        view.parent.mkdir(parents=True)
        view.write_bytes(b"view")
        batch = Batch(self.root, [self.a, self.b])
        batch.resume()
        a, b = batch.take(100)
        a.total = a.exported = 19
        batch.finish(self.a, 0, True, "", 101)
        b.total, b.exported = 209, 81
        batch.pause("cancelled", 110)
        batch.save()
        Batch.remove_saved(self.root, self.a, tuple(batch.jobs))
        remaining = Batch.load(self.root)
        self.assertEqual(list(remaining.jobs), [self.b])
        self.assertEqual(remaining.status, "cancelled")
        self.assertFalse(remaining.finished)
        self.assertEqual((remaining.jobs[self.b].exported, remaining.jobs[self.b].total), (81, 209))
        report = self.root / "report.csv"
        remaining.report(report)
        with report.open(encoding="utf-8-sig", newline="") as stream:
            row, = csv.DictReader(stream)
        self.assertEqual((row["邮箱"], row["已导出"]), (self.b, "81"))
        remaining.resume()
        self.assertEqual([j.email for j in remaining.take(200)], [self.b])
        self.assertTrue(a.has_backup(self.root))
        self.assertEqual(view.read_bytes(), b"view")

    def test_remove_last_pending_and_failed_jobs_recomputes_terminal_status(self):
        self.backup(self.a)
        batch = Batch(self.root, [self.a, self.b, self.c])
        batch.resume()
        a, b, c = batch.take(100)
        a.total = a.exported = 1
        batch.finish(self.a, 0, True, "", 101)
        b.retries = 3
        batch.finish(self.b, 1, False, "导出失败", 102)
        batch.finish(self.c, 1, False, "暂时无法连接", 103)
        batch.pause("cancelled")
        path = batch.save()
        batch = Batch.remove_saved(self.root, c.email, tuple(batch.jobs))
        self.assertEqual(batch.status, "failed")
        batch = Batch.remove_saved(self.root, b.email, tuple(batch.jobs))
        self.assertEqual((batch.status, Batch.load(self.root).status), ("completed", "completed"))
        self.assertIsNone(Batch.remove_saved(self.root, a.email, tuple(batch.jobs)))
        self.assertFalse(path.exists())
        self.assertIsNone(Batch.load(self.root))
        self.assertTrue(a.has_backup(self.root))

    def test_remove_only_selected_retry_reopens_deferred_queue(self):
        batch = Batch(self.root, [self.a, self.b])
        batch.jobs[self.a].status = "failed"
        batch.resume(failed_only=True)
        batch.pause("paused")
        batch.save()
        batch = Batch.remove_saved(self.root, self.a, tuple(batch.jobs))
        self.assertFalse(batch.finished)
        self.assertTrue(Batch.load(self.root).jobs[self.b].selected)
        batch.resume()
        self.assertEqual([j.email for j in batch.take(100)], [self.b])

    def test_remove_requires_exclusive_lock_current_roster_and_atomic_write(self):
        batch = Batch(self.root, [self.a, self.b])
        path = batch.save()
        saved = path.read_bytes()
        with batch_lock(self.root), self.assertRaises(SystemExit):
            Batch.remove_saved(self.root, self.a, tuple(batch.jobs))
        with self.assertRaises(ValueError):
            Batch.remove_saved(self.root, self.a, (self.a,))
        with patch("gyb_batch.os.replace", side_effect=OSError("private")), self.assertRaises(OSError):
            Batch.remove_saved(self.root, self.a, tuple(batch.jobs))
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_resume_classifies_missing_paths_before_any_write_or_login(self):
        import gyb_batch_core as core
        from gyb_batch import RECOVERY_HINTS

        root = self.root / "批量导出"
        events = []
        session = core.Session(lambda name, **data: events.append((name, data)))
        self.addCleanup(session.pool.shutdown)
        settings = core.logic.GuiSettings(mode=core.logic.MODE_KEYLESS,
                                          impersonate_service_account="sa@p.iam.gserviceaccount.com")
        command = dict(action="batch", root=str(root), settings=settings.to_dict(), admin="")
        for issue in ("missing_folder", "missing_state", "unreadable"):
            if issue == "missing_state":
                root.mkdir()
            elif issue == "unreadable":
                (root / STATE_FILENAME).write_text("private", encoding="utf-8")
            with self.subTest(issue=issue), patch.object(session, "login") as login, \
                    patch.object(Batch, "save") as save, patch.object(Batch, "disk_check") as disk:
                with self.assertRaises(core.TaskError) as error:
                    session.run_batch(command, settings)
                self.assertEqual(str(error.exception), RECOVERY_HINTS[issue][1])
                session.execute(command)
                event, result = events[-1]
                self.assertEqual((event, result["recovery_issue"]), ("end", issue))
                self.assertTrue(result["warning"])
                self.assertEqual(result["message"], str(error.exception))
                self.assertNotIn("private", result["message"])
                self.assertEqual(root.exists(), issue != "missing_folder")
                login.assert_not_called()
                disk.assert_not_called()
                save.assert_not_called()

    def test_recheck_notice_and_reschedule_only_affected_mailboxes(self):
        import gyb_batch_core as core
        from gyb_batch import RECHECK_HINT, RECHECK_REASON

        batch = Batch(self.root, [self.a, self.b, self.c])
        batch.resume()
        for job in batch.take(100):
            self.backup(job.email)
            job.total = job.exported = 1
            batch.finish(job.email, 0, True, "", 101)
        batch.save()
        (mailbox_folder(self.root, self.a) / "0.eml").unlink()
        (mailbox_folder(self.root, self.b) / "msg-db.sqlite").unlink()
        events = []
        session = core.Session(lambda name, **data: events.append((name, data)))
        self.addCleanup(session.pool.shutdown)
        with patch.object(session, "login", side_effect=core.Stopped), self.assertRaises(core.Stopped):
            session.run_batch(dict(root=str(self.root), admin=""), core.logic.GuiSettings())
        self.assertIn(("notice", dict(message=RECHECK_HINT)), events)
        restored = Batch.load(self.root)
        for job in (restored.jobs[self.a], restored.jobs[self.b]):
            self.assertEqual((job.status, job.exported, job.reason), ("queued", 0, RECHECK_REASON))
        self.assertEqual(restored.jobs[self.c].status, "completed")

    def test_account_profiles_success_failure_and_login_failure(self):
        import gyb_batch_core as core
        events = []
        session = core.Session(lambda name, **data: events.append((name, data)))
        self.addCleanup(session.pool.shutdown)
        class Operator:
            def profile(self, email, stop):
                if email.startswith("bad"):
                    raise RuntimeError("private detail")
                return (120, 80) if email.startswith("a@") else (90, 70)
        session.operator = Operator()
        message = session.account_profiles(
            {"emails": ["a@example.org", "bad@example.org", "b@example.org", "a@example.org"]})
        rows = {d["email"]: d for name, d in events if name == "account_profile"}
        self.assertEqual(rows["a@example.org"]["messages"], 120)
        self.assertEqual(rows["b@example.org"]["messages"], 90)
        self.assertIsNone(rows["bad@example.org"]["messages"])
        self.assertTrue(rows["bad@example.org"]["error"])
        self.assertNotIn("private", rows["bad@example.org"]["error"])
        self.assertIn("失败 1 个", message)
        events.clear()
        session.account_profiles_login_failed({"emails": ["a@example.org"]})
        self.assertIn("尚未登录", events[0][1]["error"])

    def test_deleted_after_loading_is_not_recreated_by_save_or_disk_check(self):
        root = self.root / "lost"
        path = Batch(root, [self.a]).save()
        batch = Batch.load(root)
        path.unlink()
        root.rmdir()
        for operation in (batch.disk_check, batch.save):
            with self.assertRaises(OSError):
                operation()
            self.assertFalse(root.exists())

    def test_resume_skips_verified_backup_but_not_missing_database(self):
        batch = Batch(self.root, [self.a, self.b, self.c])
        batch.resume()
        for job in batch.take(100):
            job.total = job.exported = 1
            batch.finish(job.email, 0, True, "", 101)
        self.assertEqual(batch.status, "completed")
        self.backup(self.a, 2)  # One older, deleted message.
        self.backup(self.b, owner=self.c)
        batch.save()
        batch = Batch.load(self.root)
        self.assertEqual(batch.status, "paused")
        batch.resume()
        self.assertEqual([j.email for j in batch.take(102)], [self.b, self.c])

    def test_resume_rechecks_evidence_in_state_and_database(self):
        batch = Batch(self.root, [self.a])
        self.backup(self.a)
        batch.resume()
        job, = batch.take(100)
        job.exported = job.total = 1
        batch.finish(self.a, 0, True, "", 101)
        path = batch.save()
        self.assertEqual(Batch.load(self.root).status, "completed")
        for updates in ({"exit_code": 20}, {"complete": False}, {"total": 0},
                        {"total": 2, "exported": 2}):
            with self.subTest(updates=updates):
                data = batch.to_dict()
                data["jobs"][self.a].update(updates)
                path.write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(Batch.load(self.root).jobs[self.a].status, "queued")

    def test_resume_checks_active_originals_not_archived_mail_or_organized_links(self):
        batch = Batch(self.root, [self.a])
        batch.resume()
        job, = batch.take(100)
        job.total = job.exported = 1
        batch.finish(self.a, 0, True, "", 101)
        batch.save()
        self.backup(self.a, 2)
        folder = mailbox_folder(self.root, self.a)
        with closing(sqlite3.connect(folder / "msg-db.sqlite")) as conn:
            conn.executescript("""
                ALTER TABLE messages ADD COLUMN message_filename TEXT;
                UPDATE messages SET message_filename = '2025/1/1/' || message_num || '.eml';
                CREATE TABLE sync_active(uid TEXT PRIMARY KEY, size INTEGER);
                INSERT INTO sync_active VALUES ('1', 1);
            """)
        date = folder / "2025" / "1" / "1"
        date.mkdir(parents=True)
        original = date / "1.eml"
        (folder / "1.eml").rename(original)
        # The first UID has left Gmail. Its archived file is not required.
        self.assertEqual(Batch.load(self.root).status, "completed")
        (folder / "0.eml").rename(date / "0.eml")
        view = folder / "整理视图" / self.a / "收件箱"
        view.mkdir(parents=True)
        link = view / "2025-01-01_无主题_1.eml"
        try:
            os.link(original, link)
        except OSError:
            link.write_bytes(original.read_bytes())
        original.unlink()
        recovered = Batch.load(self.root)
        self.assertEqual(recovered.jobs[self.a].status, "queued")
        self.assertFalse(recovered.jobs[self.a].complete)
        original.write_bytes(b"wrong size")
        self.assertFalse(job.has_backup(self.root))
        original.write_bytes(b"x")
        self.assertTrue(job.has_backup(self.root))

    def test_legacy_resume_does_not_count_embedded_view(self):
        batch = Batch(self.root, [self.a])
        job = batch.jobs[self.a]
        job.total = job.exported = 1
        job.exit_code, job.complete = 0, True
        self.backup(self.a)
        folder = mailbox_folder(self.root, self.a)
        view = folder / "整理视图"
        view.mkdir()
        (folder / "0.eml").rename(view / "0.eml")
        self.assertFalse(job.has_backup(self.root))
        with closing(sqlite3.connect(folder / "msg-db.sqlite")) as conn:
            conn.executescript("""
                ALTER TABLE messages ADD COLUMN message_filename TEXT;
                UPDATE messages SET message_filename = '0.eml';
            """)
        self.assertFalse(job.has_backup(self.root))
        (folder / "0.eml").write_bytes(b"x")
        self.assertTrue(job.has_backup(self.root))

    def test_invalid_state_and_mailbox_paths(self):
        batch = Batch(self.root, [self.a])
        path = batch.save()
        for field, value in (("email", self.b), ("total", -1), ("complete", "true"),
                             ("status", "unknown"), ("retry_at", float("inf")),
                             ("retry_at", 1e100)):
            with self.subTest(field=field):
                data = batch.to_dict()
                data["jobs"][self.a][field] = value
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ValueError):
                    Batch.load(self.root)
        for invalid in ("{", "[]", '{"jobs":null}', '{"jobs":{"../user@example.com":{}}}'):
            path.write_text(invalid, encoding="utf-8")
            with self.assertRaises(ValueError):
                Batch.load(self.root)
        with self.assertRaises(ValueError):
            mailbox_folder(self.root, "../user@example.com")
        self.assertNotEqual(mailbox_folder(self.root, "con.test@example.com").name,
                            "con.test@example.com")
        base = "a" * 60 + "@" + "b" * 55
        self.assertNotEqual(mailbox_folder(self.root, base + ".com"),
                            mailbox_folder(self.root, base + ".net"))

    def test_disk_check_subtracts_exported_and_notes_unknown_counts(self):
        batch = Batch(self.root, [self.a, self.b])
        batch.jobs[self.a].total = 10000
        batch.jobs[self.a].exported = 9000
        with patch("gyb_batch.shutil.disk_usage") as usage:
            usage.return_value.free = RESERVE_BYTES + 1100 * AVERAGE_BYTES
            ok, info = batch.disk_check()
            self.assertTrue(ok)
            self.assertIn("200 KiB", info)
            self.assertIn("未知", info)
            usage.return_value.free = RESERVE_BYTES + 400 * AVERAGE_BYTES
            self.assertFalse(batch.disk_check()[0])
            batch.jobs[self.a].total = None
            usage.return_value.free = RESERVE_BYTES - 1
            self.assertFalse(batch.disk_check()[0])

    def test_report_and_failed_csv(self):
        batch = Batch(self.root, [self.a, self.b])
        batch.resume()
        a, b = batch.take(100)
        a.total = a.exported = 10
        a.size = 4096
        batch.finish(self.a, 0, True, "", 104)
        b.retries = 3
        b.precheck_error = "预检超时"
        b.failure_detail = "邮件 abc12345… Gmail 接口返回错误，HTTP 400（第 1 次尝试）"
        batch.finish(self.b, 20, False, "下载失败", 105)
        path = self.root / "report.csv"
        batch.report(path)
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        with path.open(encoding="utf-8-sig", newline="") as stream:
            header, good, bad = csv.reader(stream)
        self.assertEqual(header[0], "邮箱")
        self.assertEqual(good[:6], [self.a, "10", "10", "4096", "4", "已完成"])
        self.assertEqual(bad[5:], ["失败", "3", "下载失败", "预检超时",
                                   "邮件 abc12345… Gmail 接口返回错误，HTTP 400（第 1 次尝试）"])
        batch.report(path, failed_only=True)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(list(csv.reader(stream)), [header, bad])

    def test_report_replaces_existing_link_without_writing_to_original(self):
        batch = Batch(self.root, [self.a])
        original = self.root / "original.eml"
        report = self.root / "批量导出报告.csv"
        for link in (os.link, os.symlink):
            with self.subTest(link=link.__name__):
                report.unlink(missing_ok=True)
                original.write_bytes(b"original")
                try:
                    link(original, report)
                except OSError as exc:
                    self.skipTest(str(exc))
                batch.report(report)
                self.assertEqual(original.read_bytes(), b"original")
                self.assertFalse(report.samefile(original))
                self.assertIn(self.a, report.read_text(encoding="utf-8-sig"))

    def test_report_failure_keeps_previous_csv_and_cleans_temporary_file(self):
        batch = Batch(self.root, [self.a])
        path = self.root / "批量导出报告.csv"
        path.write_bytes(b"previous report")
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation), \
                 patch("gyb_batch.os." + operation, side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    batch.report(path)
                self.assertEqual(path.read_bytes(), b"previous report")
                self.assertEqual(list(self.root.iterdir()), [path])
