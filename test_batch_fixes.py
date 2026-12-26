import sqlite3, tempfile, unittest
from pathlib import Path
from unittest.mock import Mock, patch
import gyb_batch_core as core
from gyb_batch import Batch, Job
from gyb_directory import list_users

class Fixes(unittest.TestCase):
    def test_systemic_errors_pause_batch(self):
        for text in ("unauthorized_client", "signJwt permission_denied"):
            with self.assertRaises(core.TaskError):
                core.gmail_failure(Exception(text))
    def test_pagination_repeat_token_and_missing_email(self):
        svc = Mock()
        page = {"users": [{"name": {}}, {"primaryEmail": "a@example.com"}],
                "nextPageToken": "same"}
        svc.users.return_value.list.return_value.execute.return_value = page
        users = list_users(svc)
        self.assertEqual([u["email"] for u in users], ["a@example.com"])
        self.assertEqual(svc.users.return_value.list.call_count, 2)
    def test_completed_skip_requires_eml_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); folder = root / "a@example.com"; folder.mkdir()
            conn = sqlite3.connect(folder / "msg-db.sqlite")
            conn.execute("CREATE TABLE settings (name TEXT, value TEXT)")
            conn.execute("INSERT INTO settings VALUES ('email_address','a@example.com')")
            conn.execute("CREATE TABLE uids (message_num INTEGER)")
            conn.execute("CREATE TABLE messages (message_num INTEGER)")
            conn.executemany("INSERT INTO uids VALUES (?)", [(1,), (2,)])
            conn.executemany("INSERT INTO messages VALUES (?)", [(1,), (2,)])
            conn.commit(); conn.close()
            job = Job("a@example.com", total=2, exported=2, exit_code=0, complete=True)
            self.assertFalse(job.has_backup(root))
            (folder / "1.eml").write_bytes(b"x"); (folder / "2.eml").write_bytes(b"x")
            self.assertTrue(job.has_backup(root))
    def test_disk_blocks_below_estimate(self):
        with tempfile.TemporaryDirectory() as td:
            batch = Batch(Path(td), ["a@example.com"])
            batch.jobs["a@example.com"].total = 1000
            from gyb_batch import AVERAGE_BYTES, RESERVE_BYTES
            with patch("gyb_batch.shutil.disk_usage") as usage:
                usage.return_value.free = RESERVE_BYTES + 900 * AVERAGE_BYTES
                self.assertFalse(batch.disk_check()[0])
if __name__ == "__main__":
    unittest.main()
