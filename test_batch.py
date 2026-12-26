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
    AVERAGE_BYTES, RESERVE_BYTES, RETRY_DELAYS, STATE_FILENAME, Batch, mailbox_folder,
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
        batch.finish(self.b, 20, False, "下载失败", 105)
        path = self.root / "report.csv"
        batch.report(path)
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        with path.open(encoding="utf-8-sig", newline="") as stream:
            header, good, bad = csv.reader(stream)
        self.assertEqual(header[0], "邮箱")
        self.assertEqual(good[:6], [self.a, "10", "10", "4096", "4", "已完成"])
        self.assertEqual(bad[5:], ["失败", "3", "下载失败", "预检超时"])
        batch.report(path, failed_only=True)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(list(csv.reader(stream)), [header, bad])
