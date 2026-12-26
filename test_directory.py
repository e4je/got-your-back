import csv
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gyb_directory import (
    DIRECTORY_SCOPE, directory_error, get_profile, list_users, parse_emails,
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
        self.assertEqual([c.kwargs["pageToken"] for c in request.call_args_list],
                         [None, "second", "last"])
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
        for reason in ("403", "unauthorized_client", "iam.serviceAccounts.signJwt"):
            guidance = directory_error(RuntimeError(reason + " secret-example"))
            for phrase in ("Google Cloud", "Admin SDK API", "服务账号唯一 ID", "域名级委派",
                           DIRECTORY_SCOPE):
                self.assertIn(phrase, guidance)
            self.assertNotIn("secret-example", guidance)
        self.assertIn("重新登录", directory_error(RuntimeError("invalid_grant")))
        self.assertIn("限流", directory_error(RuntimeError("403 rateLimitExceeded")))
        self.assertNotIn("secret-example", directory_error(RuntimeError("secret-example")))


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
