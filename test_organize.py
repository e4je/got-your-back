"""Organized view: subject decoding, label folders, hard links, sync."""

import json
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gyb_organize as org


def make_backup(root: Path, messages):
    """messages: [(uid, subject_header_bytes, labels, date)]"""
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "msg-db.sqlite")
    conn.executescript(
        "CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE messages (message_num INTEGER PRIMARY KEY,"
        " message_filename TEXT, message_internaldate TIMESTAMP);"
        "CREATE TABLE labels (message_num INTEGER, label TEXT);"
        "CREATE TABLE uids (message_num INTEGER, uid TEXT PRIMARY KEY);")
    conn.execute("INSERT INTO settings VALUES ('email_address', ?)",
                 ("he@riniba.top",))
    for num, (uid, subject, labels, date) in enumerate(messages, 1):
        rel = Path(date[:4], str(int(date[5:7])), str(int(date[8:10])),
                   uid + ".eml")
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"From: a@example.org\r\nSubject: " + subject
                         + b"\r\n\r\nbody")
        conn.execute("INSERT INTO messages VALUES (?, ?, ?)",
                     (num, str(rel), date + " 10:00:00"))
        conn.execute("INSERT INTO uids VALUES (?, ?)", (num, uid))
        for label in labels:
            conn.execute("INSERT INTO labels VALUES (?, ?)", (num, label))
    conn.commit()
    conn.close()
    return root


class OrganizeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = temporary.name
        self.backup = Path(self.tmp) / "backup"
        self.view = Path(self.tmp) / "整理视图"
        self.mailbox = self.view / "he@riniba.top"

    def _backup_one(self):
        make_backup(self.backup, [
            ("aaaaaa111111", b"hello", ["INBOX", "TRASH"], "2026-12-26")])
        return next(self.backup.rglob("*.eml"))

    def _change_db(self, sql, args=()):
        conn = sqlite3.connect(self.backup / "msg-db.sqlite")
        try:
            with conn:
                conn.execute(sql, args)
        finally:
            conn.close()

    def _symlink(self, path, destination):
        try:
            path.symlink_to(destination, target_is_directory=True)
        except OSError:
            self.skipTest("Creating symlinks is not permitted on this system")

    def test_subject_mime_decode_sanitize_and_folders(self):
        make_backup(self.backup, [
            ("aaaaaa111111", "=?UTF-8?B?5Lya6K6u6YCa55+l?=".encode(),
             ["INBOX", "工作/项目A"], "2026-12-26"),
            ("bbbbbb222222", b"Re: a/b:c*d?e\"f<g>h|i", ["SENT"], "2026-12-25"),
            ("cccccc333333", b"", ["SPAM"], "2026-12-24"),
        ])
        counts = org.organize_mailbox(self.backup, self.view)
        self.assertEqual(counts["messages"], 3)
        base = self.view / "he@riniba.top"
        inbox = list((base / "收件箱").glob("*.eml"))
        self.assertEqual(len(inbox), 1)
        self.assertTrue(inbox[0].name.startswith("2026-12-26_会议通知_"))
        nested = list((base / "工作" / "项目A").glob("*.eml"))
        self.assertEqual(len(nested), 1)
        # Multi-label: same inode via hard link where supported.
        if counts["copied"] == 0:
            self.assertTrue(os.path.samefile(inbox[0], nested[0]))
        sent = list((base / "已发送").glob("*.eml"))[0].name
        for bad in '/\\:*?"<>|':
            self.assertNotIn(bad, sent)
        spam = list((base / "垃圾邮件").glob("*.eml"))[0].name
        self.assertIn("无主题", spam)

    def test_rerun_idempotent_and_label_removal_syncs_view_only(self):
        self._backup_one()
        org.organize_mailbox(self.backup, self.view)
        second = org.organize_mailbox(self.backup, self.view)
        self.assertEqual(second["linked"], 0)
        self.assertEqual(second["exists"], 2)
        self._change_db("DELETE FROM labels WHERE label='TRASH'")
        third = org.organize_mailbox(self.backup, self.view)
        self.assertEqual(third["removed"], 1)
        base = self.view / "he@riniba.top"
        self.assertFalse((base / "回收站").exists())
        self.assertTrue(list((base / "收件箱").glob("*.eml")))
        # Original EML untouched.
        self.assertTrue(list(self.backup.rglob("aaaaaa111111.eml")))

    def test_mailbox_link_to_backup_cannot_delete_originals(self):
        raw = self._backup_one()
        self.view.mkdir()
        self._symlink(self.mailbox, self.backup)
        with self.assertRaises(ValueError):
            org.organize_mailbox(self.backup, self.view)
        self.assertTrue(raw.is_file())
        self.assertFalse((self.backup / "收件箱").exists())

    def test_manual_organization_respects_export_lock_and_read_only_index(self):
        self._backup_one()
        index = self.backup / "msg-db.sqlite"
        before = index.read_bytes()
        with org.directory_lock(self.backup), self.assertRaisesRegex(RuntimeError, "锁定"):
            org.organize_existing(self.backup, self.view)
        self.assertFalse(self.view.exists())
        org.organize_existing(self.backup, self.view)
        self.assertEqual(index.read_bytes(), before)

    def test_label_link_rejected_for_creation_and_cleanup(self):
        self._backup_one()
        org.organize_mailbox(self.backup, self.view)
        trash = self.mailbox / "回收站"
        outside = Path(self.tmp) / "elsewhere"
        trash.rename(outside)
        self._symlink(trash, outside)
        with self.assertRaises(ValueError):
            org.organize_mailbox(self.backup, self.view)
        self._change_db("DELETE FROM labels WHERE label='TRASH'")
        with self.assertRaises(ValueError):
            org.organize_mailbox(self.backup, self.view)
        self.assertEqual(len(list(outside.glob("*.eml"))), 1)

    def test_windows_reparse_point_rejected_even_if_not_a_symlink(self):
        junction = mock.Mock(st_mode=stat.S_IFDIR,
                             st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with mock.patch.object(Path, "lstat", return_value=junction):
            with self.assertRaises(ValueError):
                org._check_path(self.mailbox, self.view)

    def test_manifest_cannot_delete_unrelated_or_replaced_files(self):
        self._backup_one()
        org.organize_mailbox(self.backup, self.view)
        trash = next((self.mailbox / "回收站").glob("*.eml"))
        trash.unlink()
        trash.write_bytes(b"replacement")
        unrelated = self.mailbox / "private.eml"
        unrelated.write_bytes(b"private")
        outside = self.view / "2026-12-26_other_111111.eml"
        outside.write_bytes(b"outside")
        manifest = self.mailbox / org.MANIFEST_NAME
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for relative in ("../" + outside.name, "..\\" + outside.name,
                         str(outside), "D:/" + outside.name):
            data["aaaaaa111111"]["files"][relative] = org._stamp(outside)
        manifest.write_text(json.dumps(data), encoding="utf-8")
        self._change_db("DELETE FROM labels WHERE label='TRASH'")
        org.organize_mailbox(self.backup, self.view)
        self.assertEqual(trash.read_bytes(), b"replacement")
        self.assertEqual(unrelated.read_bytes(), b"private")
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_existing_untracked_target_is_never_overwritten(self):
        self._backup_one()
        inbox = self.mailbox / "收件箱"
        inbox.mkdir(parents=True)
        conflict = inbox / "2026-12-26_hello_111111.eml"
        conflict.write_bytes(b"private")
        with self.assertRaises(FileExistsError):
            org.organize_mailbox(self.backup, self.view)
        self.assertEqual(conflict.read_bytes(), b"private")

    def test_reject_mismatched_mailbox_and_out_of_backup_source(self):
        self._backup_one()
        with self.assertRaisesRegex(ValueError, "邮箱不一致"):
            org.organize_mailbox(self.backup, self.view, "other@example.org")
        outside = Path(self.tmp) / "outside.eml"
        outside.write_bytes(b"private")
        for rel in ("../outside.eml", "..\\outside.eml", str(outside)):
            self._change_db("UPDATE messages SET message_filename=?", (rel,))
            with self.assertRaises(ValueError):
                org.organize_mailbox(self.backup, self.view)
        self.assertFalse(self.view.exists())

    def test_copy_fallback_reuse_and_refresh_without_affecting_source(self):
        raw = self._backup_one()
        with mock.patch.object(os, "link", side_effect=OSError):
            first = org.organize_mailbox(self.backup, self.view)
            self.assertEqual(first["copied"], 2)
            self.assertIn("已复制", org.summary_text(first))
            with mock.patch.object(org, "parse_subject", side_effect=AssertionError):
                second = org.organize_mailbox(self.backup, self.view)
                self.assertEqual(second["exists"], 2)
            raw.write_bytes(raw.read_bytes() + b"!")
            third = org.organize_mailbox(self.backup, self.view)
            self.assertEqual(third["copied"], 2)
            self.assertEqual(next(self.mailbox.rglob("*.eml")).read_bytes(),
                             raw.read_bytes())

    def test_missing_source_preserves_last_view_entries(self):
        raw = self._backup_one()
        org.organize_mailbox(self.backup, self.view)
        raw.unlink()
        counts = org.organize_mailbox(self.backup, self.view)
        self.assertEqual(counts["missing"], 1)
        self.assertEqual(len(list(self.mailbox.rglob("*.eml"))), 2)

    def test_long_subject_and_path_truncation(self):
        long_subject = ("很长的主题" * 60).encode("utf-8")
        make_backup(self.backup, [
            ("dddddd444444", long_subject, ["INBOX"], "2026-12-26")])
        org.organize_mailbox(self.backup, self.view)
        files = list((self.view / "he@riniba.top" / "收件箱").glob("*.eml"))
        self.assertEqual(len(files), 1)
        self.assertLessEqual(len(files[0].name), org.MAX_FILENAME)
        self.assertLessEqual(len(str(files[0])), org.MAX_PATH)

    def test_nested_long_labels_and_emoji_fit_windows_path(self):
        label = "/".join(["📧" * 60, "项目" * 30, "客户" * 30])
        make_backup(self.backup, [
            ("dddddd444444", ("📧" * 80).encode(), [label], "2026-12-26")])
        org.organize_mailbox(self.backup, self.view)
        message = next(self.mailbox.rglob("*.eml"))
        self.assertEqual(len(message.relative_to(self.mailbox).parts), 4)
        self.assertLessEqual(len(str(message).encode("utf-16-le")) // 2,
                             org.MAX_PATH)

    def test_colliding_short_ids_survive_label_changes(self):
        make_backup(self.backup, [
            ("aaaaaa111111", b"hello", ["INBOX"], "2026-12-26"),
            ("bbbbbb111111", b"hello", ["INBOX"], "2026-12-26")])
        org.organize_mailbox(self.backup, self.view)
        inbox = self.mailbox / "收件箱"
        self.assertEqual(len(list(inbox.glob("*.eml"))), 2)
        self._change_db("UPDATE labels SET label='SENT' WHERE message_num=1")
        org.organize_mailbox(self.backup, self.view)
        self.assertEqual(len(list(inbox.glob("*.eml"))), 1)
        self.assertEqual(len(list((self.mailbox / "已发送").glob("*.eml"))), 1)

    def test_batch_root_and_missing_db(self):
        root = Path(self.tmp) / "batch"
        make_backup(root / "he@riniba.top", [
            ("eeeeee555555", b"hi", ["DRAFT"], "2026-12-26")])
        results = org.organize_batch_root(root)
        self.assertEqual(len(results), 1)
        self.assertTrue(list(
            (root / "整理视图" / "he@riniba.top" / "草稿").glob("*.eml")))
        with self.assertRaises(FileNotFoundError):
            org.organize_mailbox(Path(self.tmp) / "nope", self.view)

    def test_sanitize_reserved_and_label_mapping(self):
        self.assertEqual(org.sanitize_segment("CON"), "_CON")
        self.assertEqual(org.label_folder_parts("INBOX"), ["收件箱"])
        self.assertEqual(org.label_folder_parts("工作/项目A"), ["工作", "项目A"])


if __name__ == "__main__":
    unittest.main()
