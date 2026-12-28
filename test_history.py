"""Mailbox changes through the real backup loop, with only the network replaced."""

from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from googleapiclient.http import BatchHttpRequest, HttpRequest

import gyb
import gyb_gui_logic as gui
from test_download import http_error
from test_quota import FakeClock


def record(number, event, ids, labels=()):
    items = [{"message": {"id": uid}, "labelIds": list(labels)} for uid in ids]
    return {"id": str(number), "messages": [item["message"] for item in items], event: items}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.log = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(redirect_stderr(self.log))
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.args = ["--email", "a@example.org", "--local-folder", str(self.root),
                     "--config-folder", str(self.root), "--spam-trash", "--fast-incremental"]
        self.service = Mock()
        users = self.service.users()
        users.getProfile.side_effect = lambda **kw: self.request("getProfile", kw)
        users.messages().list.side_effect = lambda **kw: self.request("messages.list", kw)
        users.history().list.side_effect = lambda **kw: self.request("history.list", kw)
        users.labels().list.side_effect = lambda **kw: self.request("labels.list", kw)
        users.messages().get.side_effect = lambda **kw: self.request("messages.get", kw)
        self.service.new_batch_http_request.side_effect = self.batch
        stack.enter_context(patch.multiple(gyb, create=True, options=None, gmail=None,
                                           sqlconn=None, sqlcur=None, allLabelIds={}, _quota_limiter=None))
        clock = FakeClock()
        stack.enter_context(patch.object(gyb.time, "monotonic", clock.time))
        stack.enter_context(patch.object(gyb.time, "sleep", clock.sleep))
        self.profile = "100"
        self.ids = ["a", "b", "a"]
        self.pages = []
        self.data = {}
        self.calls = []
        self.events = []
        self.progress = Mock()

    def request(self, method, params):
        req = HttpRequest(None, None, "https://example.invalid/?format=" + params.get("format", ""),
                          methodId="gmail.users." + method)
        self.calls.append((method, params))

        def execute():
            if method == "getProfile":
                return {"historyId": self.profile}
            if method == "messages.list":
                return {"messages": [{"id": uid} for uid in self.ids]}
            if method == "labels.list":
                return {"labels": [{"id": "INBOX", "type": "system"}]}
            page = self.pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return page

        req.execute = execute
        return req

    def batch(self):
        batch = BatchHttpRequest(batch_uri="https://example.invalid/batch")

        def execute():
            for uid in batch._order:
                value = self.data.get(uid, {})
                if isinstance(value, Exception):
                    batch._callbacks[uid](uid, None, value)
                else:
                    data = {"id": uid, "internalDate": "1700000000000", "raw": "U2FtcGxl", **value}
                    batch._callbacks[uid](uid, data, None)
        batch.execute = execute
        return batch

    def backup(self, *pages, progress=None):
        self.pages = list(pages)
        self.events.clear()
        self.calls.clear()
        self.progress.reset_mock()
        gyb.main(self.args, backup_service=self.service, backup_progress=progress or self.progress,
                 backup_status=self.events.append)
        self.assertFalse(self.pages)
        self.assertTrue(self.progress.call_args.args[-1])
        return self.events[-1]

    def rows(self, sql):
        with closing(sqlite3.connect(self.root / "msg-db.sqlite")) as db:
            return db.execute(sql).fetchall()

    def cursor(self):
        return dict(self.rows("SELECT * FROM settings")).get("history_id")

    def fetched(self):
        return [(kw["id"], kw["format"]) for method, kw in self.calls if method == "messages.get"]

    def test_full_baseline_then_paged_delta_preserves_eml_and_journals_labels(self):
        event = self.backup()
        self.assertEqual((event["mode"], event["added"]), ("full", 2))
        self.assertEqual([m for m, _ in self.calls][:2], ["getProfile", "messages.list"])
        self.assertEqual(self.cursor(), "100")
        self.assertEqual(gyb.get_quota_limiter().total_units, 126)
        deleted, = self.root.rglob("b.eml")
        # One add already appeared in the initial list, one more was deleted
        # before this run. Neither should trigger another raw GET.
        event = self.backup(
            {"historyId": "140", "history": [record(110, "messagesAdded", "acd")],
             "nextPageToken": "two"},
            {"historyId": "142", "history": [record(123, "labelsAdded", "a", ["Label_1"]),
                                             record(130, "labelsRemoved", "a", ["INBOX"]),
                                             record(141, "messagesDeleted", "bd")]})
        self.assertEqual([m for m, _ in self.calls], ["history.list", "history.list", "messages.get"])
        self.assertEqual([(p["pageToken"], p["startHistoryId"]) for _, p in self.calls[:2]],
                         [(None, "100"), ("two", "100")])
        self.assertEqual(self.fetched(), [("c", "raw")])
        self.assertEqual((event["mode"], event["added"]), ("incremental", 1))
        self.assertEqual(self.progress.call_args.args, (2, 2, 12, True))
        self.assertEqual(gyb.get_quota_limiter().total_units, 64)
        self.assertEqual(self.cursor(), "142")
        self.assertEqual(deleted.read_bytes(), b"Sample")
        self.assertEqual(self.rows("SELECT uid FROM uids ORDER BY uid"), [("a",), ("b",), ("c",)])
        self.assertEqual(self.rows("SELECT uid FROM sync_active ORDER BY uid"), [("a",), ("c",)])
        changes = self.rows("SELECT uid,event,label_ids FROM gmail_changes")
        self.assertIn(("a", "labelsAdded", '["Label_1"]'), changes)
        self.assertIn(("a", "labelsRemoved", '["INBOX"]'), changes)
        self.assertIn(("b", "messagesDeleted", "[]"), changes)
        self.assertEqual(len(changes), 7)

    def test_empty_history_no_listing_no_raw_get_and_detects_local_damage(self):
        self.backup()
        with patch.object(gyb, "message_is_backed_up", side_effect=AssertionError("full rehash")):
            event = self.backup({"nextPageToken": "more"}, {"historyId": "105"})
        self.assertEqual(event["added"], 0)
        self.assertEqual(gyb.get_quota_limiter().total_units, 4)
        first, = self.root.rglob("a.eml")
        second, = self.root.rglob("b.eml")
        first.write_bytes(b"broken")
        second.unlink()
        event = self.backup({"historyId": "107"})
        self.assertCountEqual(self.fetched(), [("a", "raw"), ("b", "raw")])
        self.assertEqual(event["added"], 0)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(self.rows("SELECT count(*) FROM messages"), [(2,)])

    def test_expiration_on_second_page_discards_partial_delta_and_rebases(self):
        self.backup()
        self.profile = "300"
        self.ids = ["a", "e"]
        event = self.backup(
            {"history": [record(102, "messagesAdded", "z")], "nextPageToken": "two"},
            http_error(404, "unfamiliarReason"))
        self.assertEqual((event["mode"], event["added"]), ("full", 1))
        self.assertEqual(self.fetched(), [("e", "raw")])
        self.assertEqual(self.cursor(), "300")
        self.assertIn(("b", "absentFromListing"), self.rows("SELECT uid,event FROM gmail_changes"))
        self.assertEqual(len(list(self.root.rglob("*.eml"))), 3)
        self.backup({"historyId": "302"})
        self.assertEqual(self.calls[0][1]["startHistoryId"], "300")

    def test_bad_data_is_replayed_without_downloading_newly_committed_peers(self):
        self.backup()
        self.data["c"] = {"raw": "!?"}
        page = {"historyId": "130", "history": [record(120, "messagesAdded", "cd")]}
        with self.assertRaises(SystemExit) as stop:
            self.backup(page)
        self.assertEqual(stop.exception.code, 20)
        self.assertEqual(self.cursor(), "100")
        self.assertEqual(self.rows("SELECT uid FROM backup_failures"), [("c",)])
        self.assertEqual(self.rows("SELECT count(*) FROM gmail_changes"), [(2,)])
        self.assertEqual(self.progress.call_args.args, (4, 3, 18, False))
        self.assertEqual([e for e in self.events if e["type"] == "sync"][-1]["added"], 1)
        self.data.clear()
        event = self.backup(page)
        self.assertEqual(self.fetched(), [("c", "raw")])
        self.assertEqual((event["added"], event["failed"]), (1, 0))
        self.assertEqual(self.cursor(), "130")
        self.assertEqual(self.rows("SELECT count(*) FROM gmail_changes"), [(2,)])
        self.assertFalse(self.rows("SELECT * FROM backup_failures"))

    def test_auth_abort_does_not_count_rolled_back_messages(self):
        self.ids = ["a", "b", "c"]
        self.data["a"] = {"raw": "!invalid!"}
        self.data["c"] = {"labelIds": ["INBOX"]}
        self.service.users().labels().list.side_effect = http_error(403, "forbidden")
        with self.assertRaises(SystemExit) as stop:
            self.backup()
        self.assertEqual(stop.exception.code, 403)
        self.assertIsNone(self.cursor())
        self.assertEqual(self.rows("SELECT count(*) FROM messages"), [(0,)])
        self.assertEqual([e["added"] for e in self.events if e["type"] == "sync"][-1], 0)
        self.data.clear()
        self.assertEqual(self.backup()["added"], 3)

    def test_missing_message_index_row_repaired_without_duplicate_or_repeat_get(self):
        self.backup()
        with closing(sqlite3.connect(self.root / "msg-db.sqlite")) as db, db:
            db.execute("DELETE FROM messages WHERE message_num=(SELECT message_num FROM uids WHERE uid='b')")
        event = self.backup({"historyId": "105"})
        self.assertEqual(self.fetched(), [("b", "raw")])
        self.assertEqual(event["added"], 0)
        self.assertEqual(self.rows("SELECT count(*) FROM messages JOIN uids USING(message_num)"), [(2,)])
        self.backup({"historyId": "106"})
        self.assertFalse(self.fetched())

    def test_unusable_profile_cannot_enable_incremental(self):
        self.profile = None
        self.backup()
        self.assertFalse(self.cursor())
        self.profile = "150"
        self.assertEqual(self.backup()["mode"], "full")
        self.assertEqual(self.cursor(), "150")
        self.assertFalse(self.fetched())

    def test_failed_metadata_refresh_keeps_checkpoint_despite_complete_eml_count(self):
        self.args.remove("--fast-incremental")
        self.backup()
        page = {"historyId": "120", "history": [record(115, "labelsRemoved", "b", ["INBOX"])]}
        self.data["b"] = {"labelIds": None}
        with self.assertRaises(SystemExit) as stop:
            self.backup(page)
        self.assertEqual(stop.exception.code, 20)
        self.assertEqual(self.progress.call_args.args, (2, 2, 12, False))
        self.assertEqual(self.cursor(), "100")
        self.assertEqual(self.rows("SELECT uid FROM backup_failures"), [("b",)])
        self.data.clear()
        self.backup(page)
        self.assertEqual(self.fetched(), [("b", "minimal")])
        self.assertEqual(self.cursor(), "120")

    def test_interrupted_incremental_keeps_old_cursor_and_replays(self):
        self.backup()
        self.args += ["--batch-size", "1"]
        page = {"historyId": "121", "history": [record(120, "messagesAdded", "cd")]}

        def stop_after_first(total, exported, size, complete):
            if exported == 3:
                raise RuntimeError("interrupted")

        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.backup(page, progress=stop_after_first)
        self.assertEqual(self.cursor(), "100")
        self.backup(page)
        self.assertEqual(self.fetched(), [("d", "raw")])
        self.assertEqual(self.cursor(), "121")

    def test_404_on_message_and_403_on_history_do_not_trigger_full_listing(self):
        self.backup()
        self.data["c"] = http_error(404, "notFound")
        # A message deleted after listing is skipped, not failed or retried:
        # the run completes and the cursor advances past it.
        self.backup({"historyId": "110", "history": [record(110, "messagesAdded", "c")]})
        self.assertNotIn("messages.list", [m for m, _ in self.calls])
        self.assertEqual(self.cursor(), "110")
        self.assertFalse(self.rows("SELECT uid FROM backup_failures"))
        with self.assertRaises(SystemExit) as stop:
            self.backup(http_error(403, "insufficientPermissions"))
        self.assertEqual(stop.exception.code, 403)
        self.assertEqual(self.cursor(), "110")
        self.backup({"historyId": "120", "history": [record(120, "messagesDeleted", "c")]})
        self.assertFalse(self.fetched())

    def test_404_tombstone_survives_replay_and_full_listing(self):
        self.backup()
        self.data["c"] = http_error(404, "notFound")
        self.data["d"] = {"raw": "!?"}
        page = {"historyId": "130", "history": [record(120, "messagesAdded", "cd")]}
        # d fails, so the cursor stays and the page replays next run; c must
        # be tombstoned now and neither requested nor reported again.
        with self.assertRaises(SystemExit) as stop:
            self.backup(page)
        self.assertEqual(stop.exception.code, 20)
        self.assertEqual(self.cursor(), "100")
        tombstone = self.rows("SELECT uid, deleted_at FROM deleted_messages")
        self.assertEqual([uid for uid, _ in tombstone], ["c"])
        self.assertTrue(tombstone[0][1])
        self.assertEqual(self.rows("SELECT uid FROM backup_failures"), [("d",)])
        self.assertEqual(self.log.getvalue().count("邮件已不存在"), 1)
        self.data.clear()
        self.log.seek(0)
        self.log.truncate()
        self.backup(page)
        self.assertEqual(self.fetched(), [("d", "raw")])
        self.assertNotIn("邮件已不存在", self.log.getvalue())
        self.assertEqual(self.cursor(), "130")
        self.assertFalse(self.rows("SELECT uid FROM backup_failures"))
        # Full reconciliation listing c again: still silent, no request.
        self.profile = "300"
        self.ids = ["a", "c", "d"]
        self.backup(http_error(404, "unfamiliarReason"))
        self.assertIn("messages.list", [m for m, _ in self.calls])
        self.assertFalse(self.fetched())
        self.assertNotIn("邮件已不存在", self.log.getvalue())
        self.assertEqual(self.cursor(), "300")

    def test_corrupt_or_repeated_history_never_advances(self):
        self.backup()
        for pages in (({},), ({"historyId": "99"},),
                      ({"historyId": "110", "history": [{"id": "101", "messagesAdded": [{}]}]},),
                      ({"historyId": "110", "history": [record(101, "messagesAdded", ["../x"])]},),
                      ({"nextPageToken": "loop"}, {"nextPageToken": "loop"})):
            with self.subTest(pages=pages), self.assertRaises(SystemExit) as stop:
                self.backup(*pages)
            self.assertEqual(stop.exception.code, 20)
            self.assertEqual(self.cursor(), "100")
            self.assertFalse(self.fetched())

    def test_empty_mailbox_generic_history_and_chat_exclusion_reconcile_in_gui(self):
        self.ids = []
        self.backup()
        self.data["chat"] = {"labelIds": ["CHAT"]}
        event = self.backup({"historyId": "103", "history": [
            {"id": "102", "messages": [{"id": "chat"}, {"id": "a"}]}]})
        self.assertEqual((event["total"], event["added"]), (1, 1))
        self.assertEqual(self.progress.call_args.args, (1, 1, 6, True))
        self.assertFalse(list(self.root.rglob("chat.eml")))
        p = gui.Progress()
        for line in self.log.getvalue().splitlines():
            gui.parse_progress_line(line, p)
        self.assertEqual((p.backed_up, p.to_backup, p.total, p.sync_text), (1, 1, 1, "增量同步 · 新增 1 封"))
        self.assertEqual(p.quota.state, "complete")

    def test_default_cli_filters_spam_and_restores_membership_on_label_removal(self):
        self.args.remove("--spam-trash")
        self.backup()
        self.data["a"] = {"labelIds": ["TRASH"]}
        self.data["c"] = {"labelIds": ["SPAM"]}
        self.backup({"historyId": "114", "history": [
            record(109, "labelsAdded", "a", ["TRASH"]), record(110, "messagesAdded", "c")]})
        self.assertEqual(self.progress.call_args.args, (1, 1, 6, True))
        self.assertFalse(list(self.root.rglob("c.eml")))
        self.assertTrue(list(self.root.rglob("a.eml")))
        self.data.clear()
        event = self.backup({"historyId": "120", "history": [record(118, "labelsRemoved", "ac")]})
        self.assertEqual(self.progress.call_args.args, (3, 3, 18, True))
        self.assertEqual(event["added"], 1)
        self.assertCountEqual(self.fetched(), [("a", "minimal"), ("c", "raw")])

    def test_refresh_only_changed_message_and_remove_final_label(self):
        self.args.remove("--fast-incremental")
        self.data["a"] = {"labelIds": ["INBOX"]}
        self.backup()
        self.assertEqual(self.rows("SELECT label FROM labels"), [("INBOX",)])
        self.data.clear()
        self.backup({"historyId": "115", "history": [record(111, "labelsRemoved", "a", ["INBOX"])]})
        self.assertEqual(self.fetched(), [("a", "minimal")])
        self.assertEqual(self.rows("SELECT label FROM labels"), [])

    def test_gui_view_follows_incremental_label_removal_without_raw_download(self):
        view = self.root / "整理视图"
        self.args.extend(["--organize-view", str(view)])
        self.data["a"] = {"labelIds": ["INBOX"]}
        self.backup()
        original, = self.root.rglob("a.eml")
        before = original.stat()
        inbox = view / "a@example.org" / "收件箱"
        self.assertEqual(len(list(inbox.glob("*.eml"))), 1)
        self.data.clear()
        self.backup({"historyId": "115", "history": [
            record(111, "labelsRemoved", "a", ["INBOX"])]})
        self.assertEqual(self.fetched(), [("a", "minimal")])
        self.assertEqual(original.stat().st_ino, before.st_ino)
        self.assertEqual(original.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertFalse(inbox.exists())
        self.assertEqual(len(list((view / "a@example.org" / "未分类").glob("*.eml"))), 2)

    def test_organization_failure_is_a_separate_safe_warning(self):
        self.args.extend(["--organize-view", str(self.root / "整理视图")])
        with patch("gyb_organize.organize_mailbox", side_effect=OSError("private data")):
            event = self.backup()
        self.assertEqual(event, {"type": "organize", "ok": False, "copied": 0, "missing": 0})
        self.assertNotIn("private data", self.log.getvalue())
        self.assertEqual(self.cursor(), "100")

    def test_search_does_not_consume_or_overwrite_mailbox_cursor(self):
        self.backup()
        self.ids = ["a"]
        self.args.append("--search=from:user@example.org")
        event = self.backup()
        self.assertEqual(event["mode"], "full")
        self.assertEqual([m for m, _ in self.calls], ["messages.list"])
        self.assertEqual(self.cursor(), "100")
        self.args.pop()
        self.args.remove("--spam-trash")
        self.profile = "121"
        self.assertEqual(self.backup()["mode"], "full")
        self.assertEqual(self.cursor(), "121")
