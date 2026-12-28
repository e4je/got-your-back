import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gyb_directory import (
    DIRECTORY_SCOPE, directory_diagnostic, directory_error, get_profile, list_users, parse_emails,
    valid_email, write_directory_csv,
)


class DirectoryTests(unittest.TestCase):
    def test_all_domains_paged_including_empty_page(self):
        directory = Mock()
        request = directory.users().list
        request.return_value.execute.side_effect = [
            {"users": [{
                "primaryEmail": "A@example.com", "name": {"fullName": "王敏"},
                "orgUnitPath": "/研发", "suspended": True, "archived": False,
                "isAdmin": False, "isDelegatedAdmin": True,
                "creationTime": "2020-01-01T00:00:00.000Z",
                "lastLoginTime": "2025-10-01T00:00:00.000Z",
                "aliases": ["dev@example.com"],
                "nonEditableAliases": ["dev@example.org"],
            }], "nextPageToken": "second"},
            {"nextPageToken": "last"},
            {"users": [{"primaryEmail": "b@example.org", "isAdmin": True, "archived": True}]},
        ]
        users = list_users(directory)
        self.assertEqual([c.kwargs.get("pageToken") for c in request.call_args_list],
                         [None, "second", "last"])
        self.assertNotIn("pageToken", request.call_args_list[0].kwargs)
        for call in request.call_args_list:
            self.assertEqual(call.kwargs["customer"], "my_customer")
            self.assertNotIn("domain", call.kwargs)
            self.assertIn("nextPageToken", call.kwargs["fields"])
            self.assertIn("isDelegatedAdmin", call.kwargs["fields"])
        self.assertEqual(users[0], dict(
            email="a@example.com", name="王敏", ou="/研发", suspended=True, archived=False,
            created="2020-01-01T00:00:00.000Z", last_login="2025-10-01T00:00:00.000Z",
            aliases=["dev@example.com", "dev@example.org"], admin=False, delegated_admin=True,
        ))
        self.assertEqual(users[1]["email"], "b@example.org")
        self.assertEqual(users[1]["aliases"], [])
        self.assertTrue(users[1]["admin"])
        self.assertTrue(users[1]["archived"])

    def test_directory_cancellation_stops_before_next_request(self):
        directory = Mock()
        request = directory.users().list
        request.return_value.execute.return_value = {
            "users": [{"primaryEmail": "user@example.org"}], "nextPageToken": "next"}
        users = list_users(directory, cancelled=Mock(side_effect=[False, True]))
        request.assert_called_once()
        self.assertEqual(len(users), 1)

    def test_profile_empty_and_missing_counts_are_distinct(self):
        gmail = Mock()
        profile = gmail.users().getProfile
        profile.return_value.execute.side_effect = [{"messagesTotal": 0, "threadsTotal": 0}, {}]
        self.assertEqual(get_profile(gmail), (0, 0))
        profile.assert_called_once_with(userId="me", fields="messagesTotal,threadsTotal")
        with self.assertRaises(KeyError):
            get_profile(gmail)

    def test_safe_directory_permission_guidance(self):
        guidance = directory_error(RuntimeError("unauthorized_client secret-example"))
        for phrase in ("域名委派", "服务账号唯一 ID", DIRECTORY_SCOPE,
                       "reason=unauthorized_client"):
            self.assertIn(phrase, guidance)
        self.assertNotIn("secret-example", guidance)
        guidance = directory_error(RuntimeError("iam.serviceAccounts.signJwt"))
        self.assertIn("Google Cloud", guidance)
        self.assertIn("Token Creator", guidance)
        self.assertIn("重新登录", directory_error(RuntimeError("invalid_grant")))
        guidance = directory_error(RuntimeError("invalid_grant: Invalid email or User ID"))
        self.assertIn("管理员邮箱", guidance)
        self.assertNotIn("账号与授权", guidance)
        self.assertIn("限流", directory_error(RuntimeError("403 rateLimitExceeded")))
        self.assertNotIn("secret-example", directory_error(RuntimeError("secret-example")))

    def test_directory_diagnostic_statuses(self):
        class HttpExc(Exception):
            def __init__(self, status, reason, message="denied for admin@example.org"):
                super().__init__("raw secret-example")
                self.resp = type("R", (), {"status": status})()
                self.content = json.dumps({"error": {
                    "code": status, "message": message, "status": "PERMISSION_DENIED",
                    "errors": [{"reason": reason}]}}).encode()

        for status, phrase in ((400, "请求参数"), (404, "未找到"), (500, "暂时不可用"),
                               (403, "用户读取"), (401, "账号与授权"), (429, "限流")):
            guidance = directory_error(HttpExc(status, "forbidden"))
            self.assertIn(phrase, guidance)
            self.assertIn(f"HTTP {status}", guidance)
            self.assertIn("reason=forbidden", guidance)
            self.assertNotIn("secret-example", guidance)
        diag = directory_diagnostic(HttpExc(403, "insufficientPermissions"))
        self.assertIn("HttpExc", diag)
        self.assertIn("status=PERMISSION_DENIED", diag)
        self.assertNotIn("secret-example", diag)
        guidance = directory_error(TimeoutError("timed out secret-example"))
        self.assertIn("admin.googleapis.com", guidance)
        self.assertNotIn("secret-example", guidance)

    def test_diagnostic_sanitizes_all_response_fields_and_limits_messages(self):
        exc = Exception("secret-raw")
        for message in ("Bearer ya29.secret-short", "refresh_token=1//secret-short",
                        "client_secret: secret-short", "https://site.invalid/?key=secret",
                        {"message": "secret-short"}):
            exc.content = json.dumps({"error": {
                "code": 403, "message": message, "status": "BAD\nsecret-status",
                "errors": [{"reason": "forbidden\nsecret-reason"}],
            }})
            for rendered in (directory_diagnostic(exc), directory_error(exc)):
                self.assertNotIn("secret", rendered)
                self.assertNotIn("\n", rendered)
                self.assertIn("HTTP 403", rendered)
        exc.content = json.dumps({"error": {
            "message": "Denied for operator@example.org.\r\n" + "字" * 300}})
        diag = directory_diagnostic(exc)
        self.assertIn("Denied for", diag)
        self.assertNotIn("operator@example.org", diag)
        self.assertNotIn("\n", diag)
        self.assertLessEqual(len(diag.split(" · ")[-1]), 200)

    def test_malformed_error_fields_do_not_mask_the_http_status(self):
        exc = Exception("secret-raw")
        exc.content = json.dumps({"error": {
            "code": 403, "errors": {"reason": "secret"}, "details": [None],
            "status": ["secret"], "message": {"token": "secret"}}})
        self.assertIn("HTTP 403", directory_error(exc))
        self.assertNotIn("secret", directory_error(exc))

    def test_iam_refresh_error_reports_correct_disabled_api(self):
        from google.auth.exceptions import RefreshError
        exc = RefreshError("private", json.dumps({"error": {
            "code": 403, "status": "PERMISSION_DENIED",
            "details": [{"reason": "SERVICE_DISABLED", "metadata": {
                "service": "iamcredentials.googleapis.com"}}]}}))
        text = directory_error(exc)
        self.assertIn("IAM Service Account Credentials API", text)
        self.assertIn("reason=SERVICE_DISABLED", text)
        self.assertNotIn("Admin SDK", text)
        self.assertNotIn("private", text)
        exc = Exception()
        exc.content = json.dumps({"error": {
            "code": 403, "errors": [{"reason": "accessNotConfigured"}]}})
        self.assertIn("Admin SDK", directory_error(exc))

    def test_transport_errors_do_not_suggest_admin_or_iam_changes(self):
        import httplib2
        import socks
        from google.auth.exceptions import TransportError
        for exc in (socks.HTTPError("403: proxy refused secret"),
                    httplib2.ServerNotFoundError("Unable to find the server secret"),
                    TransportError("Failed to reach https://example/secret:signJwt")):
            text = directory_error(exc)
            self.assertIn("测试连接", text)
            self.assertIn("admin.googleapis.com", text)
            self.assertNotIn("用户读取", text)
            self.assertNotIn("Token Creator", text)
            self.assertNotIn("secret", text)


class MailboxListTests(unittest.TestCase):
    def test_email_column_bom_quoted_values_and_line_numbers(self):
        emails, errors = parse_emails(
            '\ufeff姓名,Email Address [Required],备用邮箱\r\n'
            '"Smith, Ada", ADMIN@example.org ,wrong@example.org\r\n'
            '乙,admin@EXAMPLE.ORG,other@example.org\r\n'
            '丙,not-an-address\r\n丁\r\n戊,ok@example.org')
        self.assertEqual(emails, ["admin@example.org", "ok@example.org"])
        self.assertEqual(errors, ["第 4 行：not-an-address", "第 5 行：邮箱为空"])

    def test_chinese_header_paste_and_headerless_csv(self):
        for text in ("姓名;邮箱地址\n甲;a@example.com\n乙;b@example.org",
                     "a@example.com,甲\nb@example.org,乙",
                     "\n A@example.com\n\nb@example.org \na@EXAMPLE.com"):
            self.assertEqual(parse_emails(text), (["a@example.com", "b@example.org"], []))

    def test_invalid_addresses(self):
        for address in ("bad", "a@domain", "a@example..org", ".a@example.org",
                        "a@@example.org", "x y@example.org", "a@-x.example.org",
                        "x:y@example.org", "../a@example.org", "a\\b@example.org",
                        "a..b@example.org", "a@example.org/path"):
            self.assertFalse(valid_email(address), address)
        self.assertTrue(valid_email("a+b.c_d@sub-domain.example.org"))

    def test_csv_import_round_trip_counts_and_failure(self):
        users = [
            dict(email="a@example.com", name="王敏", admin=True, aliases=["b@example.org"],
                 messages=0, threads=0, created="2022-12-01T12:30:00Z"),
            dict(email="-c@example.com", name="=1+2", suspended=True, archived=True,
                 delegated_admin=True, error="邮箱已停用"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "users.csv"
            write_directory_csv(path, users)
            self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(parse_emails(path.read_text(encoding="utf-8")),
                             (["a@example.com", "-c@example.com"], []))
        self.assertEqual(rows[0]["创建时间"], users[0]["created"])
        self.assertEqual(rows[0]["超级管理员"], "是")
        self.assertEqual(rows[0]["别名"], "b@example.org")
        self.assertEqual(rows[0]["邮件封数"], "0")
        self.assertEqual(rows[0]["会话数"], "0")
        self.assertEqual(rows[1]["姓名"], "'=1+2")
        self.assertEqual(rows[1]["停用"], "是")
        self.assertEqual(rows[1]["归档"], "是")
        self.assertEqual(rows[1]["委派管理员"], "是")
        self.assertEqual(rows[1]["邮件封数"], "")
        self.assertEqual(rows[1]["查询失败原因"], "邮箱已停用")


class DirectoryPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 GUI dependency not installed")
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from gyb_directory_gui import DirectoryPage
        self.page = DirectoryPage()
        self.addCleanup(self.page.close)
        self.page.set_users([
            dict(email="a@example.org", aliases=["finance@example.org"]),
            dict(email="b@example.org", suspended=True),
            dict(email="c@example.org", archived=True),
        ])

    def test_admin_guidance_and_busy_lock(self):
        page = self.page
        page.set_users([])
        page.show()
        self.app.processEvents()
        fetch = Mock()
        page.fetch.connect(fetch)
        page.set_status("已保存清单")
        for address, hint in (("   ", "请填写"), ("admin@", "admin@example.com")):
            with self.subTest(address=address):
                page.set_admin(address)
                self.assertFalse(page.fetch_button.isEnabled())
                self.assertTrue(page.admin_hint.isVisible())
                self.assertIn(hint, page.admin_hint.text())
                page.empty_button.setFocus()
                page.empty_button.click()
                self.assertIs(page.focusWidget(), page.admin)
                fetch.assert_not_called()
        page.set_admin(" admin@example.org ")
        self.assertTrue(page.fetch_button.isEnabled())
        self.assertTrue(page.admin_hint.isHidden())
        self.assertEqual(page.status.text(), "已保存清单")
        self.assertEqual(page.empty_button.text(), page.fetch_button.text())
        page.empty_button.click()
        fetch.assert_called_once_with("admin@example.org", False)
        page.set_busy(True)
        page.set_admin("other@example.org")
        self.assertFalse(page.fetch_button.isEnabled())
        self.assertFalse(page.empty_button.isEnabled())
        self.assertEqual(page.empty_button.text(), page.fetch_button.text())
        page.set_busy(False)
        self.assertTrue(page.fetch_button.isEnabled())
        self.assertTrue(page.empty_button.isEnabled())

    def test_hidden_checked_users_are_counted_before_transfer(self):
        page = self.page
        page._select("all")
        self.assertEqual(page.selection_note.property("state"), "")
        page.state.setCurrentText("启用")
        self.assertEqual(page.selection_note.property("state"), "warn")
        self.assertIn("全部 3 个", page.selection_note.text())
        self.assertIn("2 个不在当前筛选结果", page.selection_note.text())
        page.search.setText("no match")
        self.assertIn("3 个不在当前筛选结果", page.selection_note.text())
        selected = []
        page.selected.connect(selected.extend)
        page.send.click()
        self.assertEqual(selected, ["a@example.org", "b@example.org", "c@example.org"])
        page._reset_filters()
        self.assertEqual(page.selection_note.property("state"), "")
        page.state.setCurrentText("停用")
        page._select("clear")
        self.assertEqual(page.selection_note.property("state"), "")
        self.assertFalse(page.send.isEnabled())

    def test_filtered_selection_and_transfer(self):
        page = self.page
        page._select("enabled")
        self.assertEqual(page._checked(), ["a@example.org"])
        page.state.setCurrentText("停用")
        page._select("all")
        self.assertEqual(page._checked(), ["a@example.org", "b@example.org"])
        page.state.setCurrentText("归档")
        page._select("invert")
        self.assertEqual(len(page._checked()), 3)
        page._select("clear")
        self.assertFalse(page.send.isEnabled())
        page.state.setCurrentIndex(0)
        page.search.setText("FINANCE")
        page._select("all")
        selected = []
        page.selected.connect(selected.extend)
        page.send.click()
        self.assertEqual(selected, ["a@example.org"])

    def test_profile_progress_and_cancellation(self):
        page = self.page
        page.set_admin("admin@example.org")
        page.profiles.setChecked(True)
        fetch, cancel = Mock(), Mock()
        page.fetch.connect(fetch)
        page.cancel.connect(cancel)
        page.fetch_button.click()
        fetch.assert_called_once_with("admin@example.org", True)
        page.set_busy(True)
        page.set_profile("a@example.org", None, None, "查询出错")
        page.set_profile("b@example.org", 0, 0, "")
        page.cancel_button.click()
        cancel.assert_called_once()
        self.assertFalse(page.cancel_button.isEnabled())
        page.set_busy(False)
        self.assertEqual(page.table.item(0, 3).text(), "查询失败")
        self.assertEqual(page.table.item(1, 3).text(), "0")
        self.assertEqual(page.table.item(2, 3).text(), "—")
        self.assertEqual(page.users[0]["error"], "查询出错")
        self.assertTrue(page.csv.isEnabled())


class DelegatedTokenTests(unittest.TestCase):
    def test_directory_delegation_scope_and_subject(self):
        from unittest.mock import MagicMock
        import gyb_batch_core
        source = MagicMock(valid=True)
        operator = gyb_batch_core.Operator(
            source, "email-export@email-export-518914.iam.gserviceaccount.com")
        made = MagicMock()
        with patch.object(gyb_batch_core.impersonated_credentials,
                          "Credentials", return_value=made) as factory, \
             patch.object(gyb_batch_core.gyb, "_createHttpObj",
                          return_value=MagicMock()):
            result = operator.delegated("he@riniba.top", DIRECTORY_SCOPE)
        self.assertIs(result, made)
        kwargs = factory.call_args.kwargs
        self.assertEqual(kwargs["target_scopes"], [DIRECTORY_SCOPE])
        self.assertEqual(kwargs["subject"], "he@riniba.top")
        self.assertEqual(
            kwargs["target_principal"],
            "email-export@email-export-518914.iam.gserviceaccount.com")
        made.refresh.assert_called_once()
