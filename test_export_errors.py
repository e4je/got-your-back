"""Offline regression tests for export failures and their user-visible diagnostics."""

from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import errno
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from google.auth.exceptions import RefreshError
from googleapiclient.http import BatchHttpRequest, HttpRequest

import gyb
import gyb_batch_core as core
from gyb_batch_worker import failure
import gyb_gui_logic as gui
from test_download import http_error
from test_quota import FakeClock


class ExportFailures(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(redirect_stderr(self.output))
        self.folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.args = ["--email", "user@example.org", "--action", "backup",
                     "--local-folder", str(self.folder), "--spam-trash", "--fast-incremental"]
        self.client = Mock()
        self.client.new_batch_http_request.side_effect = self.batch
        self.client.users().getProfile().execute.return_value = {"historyId": "123"}
        self.client.users().messages().list().execute.return_value = {
            "messages": [{"id": uid} for uid in "abc"]}
        self.client.users().messages().get.return_value = HttpRequest(
            None, None, "https://example.invalid/?format=raw", methodId="gmail.users.messages.get")
        self.conn = stack.enter_context(closing(sqlite3.connect(":memory:")))
        stack.enter_context(patch.multiple(
            gyb, create=True, options=gyb.SetupOptionParser(self.args), gmail=self.client,
            sqlconn=self.conn, sqlcur=self.conn.cursor(), thread_msgid_map={}, allLabelIds={},
            _quota_limiter=None))
        clock = FakeClock()
        limiter = gyb.QuotaLimiter(clock=clock.time, sleep=clock.sleep)
        stack.enter_context(patch.object(gyb, "get_quota_limiter", return_value=limiter))
        self.requests = []
        self.bad = {}

    def batch(self):
        batch = BatchHttpRequest(batch_uri="https://example.invalid/batch")

        def execute():
            for uid in batch._order:
                self.requests.append(uid)
                data = {"id": uid, "raw": "U2FtcGxl", "internalDate": "1700000000000"}
                error = self.bad.get(uid)
                if isinstance(error, dict):
                    data.update(error)
                    error = None
                batch._callbacks[uid](uid, data if not error else None, error)
        batch.execute = execute
        return batch

    def test_malformed_raw_continues_and_resume_only_fetches_bad_message(self):
        self.bad["b"] = {"raw": "!invalid!"}
        progress = Mock()
        with self.assertRaises(SystemExit) as stop:
            gyb.main(self.args, backup_service=self.client, backup_progress=progress)
        self.assertEqual(stop.exception.code, 20)
        self.assertEqual(self.requests, list("abc"))
        self.assertEqual(progress.call_args.args[:2], (3, 2))
        self.assertFalse(progress.call_args.args[-1])
        self.assertNotIn("!invalid!", self.output.getvalue())
        db = self.folder / "msg-db.sqlite"
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT uid FROM backup_failures").fetchall(), [("b",)])
            self.assertEqual(conn.execute("SELECT uid FROM uids ORDER BY uid").fetchall(),
                             [("a",), ("c",)])
        self.bad.clear()
        gyb.main(self.args, backup_service=self.client, backup_progress=progress)
        self.assertEqual(self.requests, list("abcb"))
        self.assertTrue(progress.call_args.args[-1])
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM uids").fetchone(), (3,))
            self.assertEqual(conn.execute("SELECT count(*) FROM backup_failures").fetchone(), (0,))

    def test_partial_sql_and_malformed_labels_do_not_commit(self):
        self.conn.execute("CREATE TABLE saved (uid TEXT)")
        self.bad["b"] = {"labelIds": None}

        def save(data):
            self.conn.execute("INSERT INTO saved VALUES (?)", (data["id"],))
            if data["id"] == "c":
                raise RuntimeError("private body")

        failed, progress = set(), Mock()
        gyb.read_batch(list("abcd"), "backup", save, failed, progress)
        self.assertEqual(failed, {"b", "c"})
        self.assertEqual(self.conn.execute("SELECT * FROM saved").fetchall(), [("a",), ("d",)])
        self.assertFalse(self.conn.in_transaction)
        progress.assert_called_once_with(2)
        self.assertNotIn("private body", self.output.getvalue())

    def test_retry_budget_includes_pending_uids_in_failures(self):
        self.bad["a"] = http_error(429, "rateLimitExceeded", 3600)
        failed = set()
        with self.assertRaises(SystemExit) as stop:
            gyb.read_batch(["a"], "backup", Mock(), failed, Mock())
        self.assertEqual(stop.exception.code, 20)
        self.assertEqual(failed, {"a"})

    def test_chat_replace_failure_leaves_original_intact(self):
        data = {"id": "a", "internalDate": "1700000000000", "payload": {"body": {"data": "YQ=="}}}
        dest = self.folder / "2023" / "11" / "14" / "a.eml"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"original")
        with patch.object(gyb.os, "replace", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                gyb.backup_chat("a", data, None)
        self.assertEqual(dest.read_bytes(), b"original")
        self.assertFalse(list(self.folder.rglob("*.part")))

    @unittest.skipUnless(hasattr(os, "O_DIRECTORY"), "POSIX directory fsync")
    def test_directory_fsync_unsupported_vs_disk_error(self):
        with patch.object(gyb.os, "fsync", side_effect=OSError(errno.EINVAL, "unsupported")):
            gyb._sync_directory(self.folder)
        with patch.object(gyb.os, "fsync", side_effect=OSError(errno.EIO, "disk error")):
            with self.assertRaises(OSError):
                gyb._sync_directory(self.folder)

    @unittest.skipUnless(os.name == "posix", "POSIX lock directory")
    def test_lock_directory_is_private_and_rejects_symlink(self):
        old = self.folder / "gyb-locks"
        old.mkdir(mode=0o700)
        private = self.folder / f"gyb-locks-{os.geteuid()}"
        with patch.object(tempfile, "gettempdir", return_value=str(self.folder)):
            with gyb.export_lock("mailbox"):
                self.assertEqual(private.stat().st_mode & 0o777, 0o700)
                self.assertFalse(list(old.iterdir()))
            private.rename(self.folder / "saved")
            private.symlink_to(old, target_is_directory=True)
            with self.assertRaises(SystemExit), gyb.export_lock("mailbox"):
                self.fail("unsafe lock directory accepted")


class AuthFailures(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(redirect_stdout(io.StringIO()))
        self.args = ["--email", "user@example.org",
                     "--config-folder", stack.enter_context(tempfile.TemporaryDirectory()),
                     "--impersonate-service-account",
                     "backup@project.iam.gserviceaccount.com"]
        stack.enter_context(patch.multiple(
            gyb, create=True, options=gyb.SetupOptionParser(self.args), sqlconn=None,
            _quota_limiter=None))

    def test_initial_refresh_is_classified_without_raw_exception(self):
        for action, error, kind, hint in (
            ("backup", "403 PERMISSION_DENIED", "signjwt_missing", "iam.serviceAccounts.signJwt"),
            ("count", "unauthorized_client", "dwd_not_authorized", gui.READONLY_SCOPE),
            ("count", "invalid_grant: Invalid email or User ID", "mailbox_unavailable", "邮箱"),
            ("backup", "signJwt 401 UNAUTHENTICATED", "token_expired", "登录"),
        ):
            exc = RefreshError(error, "private-oauth-data")
            with self.subTest(action=action, error=error), redirect_stderr(io.StringIO()) as output, \
                 patch.object(gyb, "doGYBCheckForUpdates"), patch.object(gyb, "getCloudCredentials"), \
                 patch("google.auth.impersonated_credentials.Credentials") as credentials:
                credentials.return_value.refresh.side_effect = exc
                with self.assertRaises(SystemExit) as stop:
                    gyb.main(self.args + ["--action", action])
                self.assertEqual(stop.exception.code, 1)
                self.assertIn(hint, output.getvalue())
                self.assertNotIn("private-oauth-data", output.getvalue())
                self.assertEqual(gui.classify_error(output.getvalue(), 1, gui.MODE_KEYLESS).kind, kind)
                if kind in ("signjwt_missing", "dwd_not_authorized"):
                    with self.assertRaisesRegex(core.TaskError, hint):
                        core.gmail_failure(exc)

    def test_gmail_403_and_credential_refresh_keep_distinct_diagnostics(self):
        forbidden = http_error(403, "PERMISSION_DENIED")
        self.assertEqual(core.gmail_failure(forbidden), failure(403)[1])
        for exc, kind in ((forbidden, "gmail_forbidden"),
                          (RefreshError("signJwt denied private-token"), "signjwt_missing")):
            request = Mock(methodId="gmail.users.messages.list")
            request.execute.side_effect = exc
            with self.subTest(kind=kind), redirect_stderr(io.StringIO()) as output:
                with self.assertRaises(SystemExit) as stop:
                    gyb.callGAPI(request, None)
                self.assertEqual(stop.exception.code, 403)
                self.assertNotIn("private-token", output.getvalue())
                self.assertEqual(gui.classify_error(output.getvalue(), 403, gui.MODE_KEYLESS).kind,
                                 kind)

    def test_generic_403_preserves_quota_precedence(self):
        for reason, expected in (("forbidden", "gmail_forbidden"),
                                 ("userRateLimitExceeded", "quota"),
                                 ("dailyLimitExceeded", "daily_limit")):
            error = gui.classify_error("HTTP 403 " + reason, 403, gui.MODE_KEYLESS)
            self.assertEqual(error.kind, expected)

    def test_api_and_network_errors_do_not_echo_third_party_payloads(self):
        req = Mock(methodId="gmail.users.messages.list")
        for exc in (http_error(400, "private-OAuth-content"), OSError("private-OAuth-content")):
            req.execute.side_effect = exc
            with patch.object(gyb, "MAX_RETRY_WAIT_SECONDS", 0), \
                    redirect_stderr(io.StringIO()) as out, \
                    self.assertRaises(SystemExit):
                gyb.callGAPI(req, None)
            self.assertNotIn("private-OAuth-content", out.getvalue())


class MessageFailureDiagnostics(ExportFailures):
    def test_http_400_logged_and_recorded_with_category(self):
        self.bad["b"] = http_error(400, "invalidArgument")
        with self.assertRaises(SystemExit) as stop:
            gyb.main(self.args, backup_service=self.client, backup_progress=Mock())
        self.assertEqual(stop.exception.code, 20)
        out = self.output.getvalue()
        self.assertIn("邮件 b… 导出失败：Gmail 接口返回错误，HTTP 400，invalidArgument", out)
        with closing(sqlite3.connect(self.folder / "msg-db.sqlite")) as conn:
            row = conn.execute(
                "SELECT uid, category, http_status, reason, attempts FROM backup_failures"
            ).fetchone()
        self.assertEqual(row, ("b", "http_error", 400, "invalidArgument", 1))

    def test_malformed_raw_logged_as_invalid_data(self):
        self.bad["b"] = {"raw": "!invalid!"}
        with self.assertRaises(SystemExit):
            gyb.main(self.args, backup_service=self.client, backup_progress=Mock())
        self.assertIn("邮件 b… 导出失败：邮件数据异常，无法保存", self.output.getvalue())
        with closing(sqlite3.connect(self.folder / "msg-db.sqlite")) as conn:
            row = conn.execute("SELECT category FROM backup_failures").fetchone()
        self.assertEqual(row, ("invalid_data",))

    def test_deleted_message_skipped_not_failed(self):
        self.bad["b"] = http_error(404, "notFound")
        progress = Mock()
        gyb.main(self.args, backup_service=self.client, backup_progress=progress)
        self.assertIn("邮件 b… 导出失败：邮件已不存在，已跳过，HTTP 404",
                      self.output.getvalue())
        self.assertEqual(progress.call_args.args[:2], (2, 2))
        self.assertTrue(progress.call_args.args[-1])
