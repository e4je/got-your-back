"""Offline tests for exported-account scanning and deletion."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from gyb_accounts import AccountRecord, delete_account, gmail_difference, scan_accounts


class AccountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def mailbox(self, email, count=2):
        folder = self.root / email
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder / "msg-db.sqlite")) as conn:
            conn.executescript("""
                CREATE TABLE settings(name, value);
                CREATE TABLE messages(message_num PRIMARY KEY);
                CREATE TABLE uids(message_num, uid PRIMARY KEY);
            """)
            conn.execute("INSERT INTO settings VALUES ('email_address', ?)", (email,))
            for num in range(count):
                conn.execute("INSERT INTO messages VALUES (?)", (num,))
                conn.execute("INSERT INTO uids VALUES (?, ?)", (num, str(num)))
            conn.commit()
        for num in range(count):
            (folder / f"{num}.eml").write_bytes(b"x" * 100)
        return folder

    def test_scan_statistics_and_broken_folders(self):
        self.mailbox("a@example.com", 3)
        view = self.root / "整理视图" / "a@example.com" / "收件箱"
        view.mkdir(parents=True)
        (view / "x.eml").write_bytes(b"y")
        broken = self.root / "b@example.com"
        broken.mkdir()
        (broken / "msg-db.sqlite").write_bytes(b"not a database")
        empty = self.root / "c@example.com"
        empty.mkdir()
        (empty / "note.txt").write_text("hi")
        (self.root / "random").mkdir()
        records = {r.email: r for r in scan_accounts(self.root)}
        self.assertEqual(set(records), {"a@example.com", "b@example.com", "c@example.com"})
        self.assertEqual((records["a@example.com"].count,
                          records["a@example.com"].status,
                          records["a@example.com"].organized), (3, "正常", True))
        self.assertGreaterEqual(records["a@example.com"].size, 300)
        self.assertGreater(records["a@example.com"].modified, 0)
        self.assertEqual(records["b@example.com"].status, "数据库损坏")
        self.assertIsNone(records["b@example.com"].count)
        self.assertEqual(records["c@example.com"].status, "无数据库")

    def test_gmail_difference(self):
        self.assertEqual(gmail_difference(120, 100), 20)
        self.assertEqual(gmail_difference(90, 100), -10)  # deleted mail retained locally
        self.assertIsNone(gmail_difference(None, 100))
        self.assertIsNone(gmail_difference(120, None))

    def test_scan_single_folder(self):
        folder = self.mailbox("solo@example.com", 1)
        records = scan_accounts("", folder, "solo@example.com")
        self.assertEqual([(r.email, r.source, r.count) for r in records],
                         [("solo@example.com", "单邮箱导出", 1)])

    def test_delete_removes_mailbox_and_organized_view(self):
        folder = self.mailbox("a@example.com")
        view = self.root / "整理视图" / "a@example.com"
        view.mkdir(parents=True)
        (view / "x.eml").write_bytes(b"y")
        record, = scan_accounts(self.root)
        delete_account(record)
        self.assertFalse(folder.exists())
        self.assertFalse(view.exists())

    def test_delete_rejects_outside_and_symlink(self):
        outside = self.root.parent / "outside-mailbox"
        outside.mkdir(exist_ok=True)
        self.addCleanup(lambda: outside.rmdir() if outside.exists() else None)
        record = AccountRecord("a@example.com", outside, self.root, "批量导出",
                               0, 0, 0.0, False, "正常")
        with self.assertRaises(ValueError):
            delete_account(record)
        self.assertTrue(outside.exists())
        target = self.mailbox("real@example.com")
        link = self.root / "link@example.com"
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unavailable")
        records = {r.email: r for r in scan_accounts(self.root)}
        self.assertEqual(records["link@example.com"].status, "链接目录")
        self.assertFalse(records["link@example.com"].deletable)
        with self.assertRaises(ValueError):
            delete_account(records["link@example.com"])
        self.assertTrue(target.exists())


if __name__ == "__main__":
    unittest.main()
