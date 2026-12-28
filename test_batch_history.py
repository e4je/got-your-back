"""Read-only archive previews and rejoining an existing mailbox."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import gyb
import gyb_batch_core as core
from gyb_batch import (
    RESERVE_BYTES, Batch, Job, backup_count, backup_hint, mailbox_folder,
)


EMAIL = "one@example.org"


class BatchHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = mailbox_folder(self.root, EMAIL)
        self.db = self.folder / "msg-db.sqlite"

    def archive(self, owner=EMAIL.upper()):
        self.folder.mkdir()
        with closing(sqlite3.connect(self.db)) as db, db:
            gyb.initializeDB(db, owner)
            # The second message has since been deleted from Gmail. The
            # orphaned third UID does not correspond to a local message.
            db.executescript("""
                INSERT INTO messages VALUES (1, '1.eml', NULL), (2, '2.eml', NULL);
                INSERT INTO uids VALUES (1, 'a'), (2, 'b'), (3, 'c');
                CREATE TABLE sync_active (uid TEXT PRIMARY KEY, size INTEGER);
                INSERT INTO sync_active VALUES ('a', 1);
            """)
        for name in ("1.eml", "2.eml"):
            (self.folder / name).write_bytes(b"x")

    def test_preview_is_read_only_counts_archive_and_checks_owner(self):
        self.archive()
        with patch("gyb_batch.sqlite3.connect", wraps=sqlite3.connect) as connect:
            count = backup_count(self.root, EMAIL)
            connect.assert_called_once_with(
                self.db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)
        self.assertEqual(count, 2)
        self.assertIn("已有备份 2 封", backup_hint(count))
        self.assertIn("增量", backup_hint(count))
        self.assertFalse(backup_hint(0))
        self.assertFalse(backup_hint(None))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE settings SET value='other@example.org' WHERE name='email_address'")
        self.assertIsNone(backup_count(self.root, EMAIL))

    def test_paused_preview_is_checked_again_after_database_changes(self):
        self.archive()
        batch = Batch(self.root, [EMAIL])
        batch.jobs[EMAIL].backup_count = 123
        batch.save()
        self.assertEqual(Batch.load(self.root).jobs[EMAIL].backup_count, 2)
        self.db.unlink()
        self.assertIsNone(Batch.load(self.root).jobs[EMAIL].backup_count)
        self.assertIn("全量核对清单", backup_hint(2, "full"))
        self.assertIn("增量核验", backup_hint(2, "incremental"))

    def test_missing_locked_invalid_and_linked_databases_give_no_hint(self):
        self.assertIsNone(backup_count(self.root, EMAIL))
        self.assertFalse(self.folder.exists())
        self.archive()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertIsNone(backup_count(self.root, EMAIL))
        original = self.db.rename(self.root / "other.sqlite")
        self.db.write_bytes(b"invalid")
        self.assertIsNone(backup_count(self.root, EMAIL))
        self.db.unlink()
        try:
            self.db.symlink_to(original)
        except OSError:
            return  # Windows may not grant symlink privileges.
        self.assertIsNone(backup_count(self.root, EMAIL))

    def test_remove_completed_and_rejoin_previews_archive_without_claiming_progress(self):
        self.archive()
        previous = Batch(self.root, [EMAIL])
        previous.resume()
        job, = previous.take(100)
        job.total = job.exported = 1
        previous.finish(EMAIL, 0, True, "", 102)
        previous.save()
        self.assertEqual(Batch.load(self.root).status, "completed")
        self.assertIsNone(Batch.remove_saved(self.root, EMAIL, expected=tuple(previous.jobs)))
        self.assertEqual(backup_count(self.root, EMAIL), 2)
        self.assertEqual((self.folder / "1.eml").read_bytes(), b"x")

        snapshots = []
        session = core.Session(lambda name, **kw: snapshots.append(kw.get("batch")))
        self.addCleanup(session.pool.shutdown)
        command = dict(root=str(self.root), emails=[EMAIL], parallel=1, precheck=True, admin="")
        with patch.object(session, "login", side_effect=core.Stopped), self.assertRaises(core.Stopped):
            session.run_batch(command, core.logic.GuiSettings())
        first = next(snapshot["jobs"][EMAIL] for snapshot in snapshots if snapshot)
        self.assertEqual(first["backup_count"], 2)
        self.assertEqual((first["exported"], first["added"], first["status"]), (0, 0, "queued"))
        self.assertEqual(Batch.load(self.root).jobs[EMAIL].backup_count, 2)

    def test_incremental_preflight_does_not_require_space_for_entire_mailbox(self):
        batch = Batch(self.root, [EMAIL])
        job = batch.jobs[EMAIL]
        job.total = 100000
        job.backup_count = 99999
        with patch("gyb_batch.shutil.disk_usage") as usage:
            usage.return_value.free = RESERVE_BYTES + 1024 ** 2
            ok, message = batch.disk_check()
            self.assertTrue(ok)
            self.assertIn("已有备份待核验", message)
            self.assertIn("预计剩余 1 封", message)
            self.assertEqual(job.exported, 0)
            job.backup_count = 1
            self.assertFalse(batch.disk_check()[0])
            job.backup_count = 99999
            job.exported = 5000
            self.assertFalse(batch.disk_check()[0])
            job.exported = 0
            usage.return_value.free = RESERVE_BYTES - 1
            self.assertFalse(batch.disk_check()[0])

    def test_preview_survives_listing_until_first_verified_progress(self):
        job = Job(EMAIL, status="running", backup_count=123)
        pipe = Mock()
        with patch("gyb_batch_worker.multiprocessing.get_context") as context:
            context.return_value.Pipe.return_value = pipe, Mock()
            worker = core.MailboxWorker(job, [], None, None)
        worker.process.exitcode = None
        pipe.poll.side_effect = [True, False, True, False]
        pipe.recv.side_effect = [("sync", "incremental", 0, 0), ("progress", 2, 0, 0, False)]
        worker.poll()
        self.assertEqual((job.sync_mode, job.backup_count), ("incremental", 123))
        worker.poll()
        self.assertIsNone(job.backup_count)
        self.assertEqual((job.total, job.exported), (2, 0))

    def test_legacy_and_invalid_preview_counts(self):
        self.assertIsNone(Job.restore(EMAIL, dict(email=EMAIL)).backup_count)
        for value in (-1, True, "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Job.restore(EMAIL, dict(email=EMAIL, backup_count=value))
