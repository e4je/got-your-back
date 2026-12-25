"""Headless tests for the GUI's pure logic (no display, no network)."""

import tempfile
import unittest
from pathlib import Path

import gyb_gui_logic as logic
from gyb_gui_logic import GuiSettings


def settings(**kwargs):
    base = dict(email="user@example.com", local_folder="/tmp/backup")
    base.update(kwargs)
    return GuiSettings(**base)


class ArgsTests(unittest.TestCase):
    def test_personal_backup_args(self):
        s = settings(mode=logic.MODE_PERSONAL, client_secrets_path="/x/cs.json")
        args = logic.build_core_args(s, "backup", Path("/cfg"))
        self.assertEqual(args[args.index("--action") + 1], "backup")
        self.assertIn("--local-folder", args)
        self.assertNotIn("--service-account", args)
        self.assertEqual(args[args.index("--config-folder") + 1], "/cfg")

    def test_service_account_args(self):
        s = settings(mode=logic.MODE_SERVICE_ACCOUNT, service_account_path="/x/sa.json")
        args = logic.build_core_args(s, "count", Path("/cfg"))
        self.assertIn("--service-account", args)
        self.assertNotIn("--local-folder", args)

    def test_keyless_args(self):
        sa = "backup@proj.iam.gserviceaccount.com"
        s = settings(mode=logic.MODE_KEYLESS, impersonate_service_account=sa)
        args = logic.build_core_args(s, "backup", Path("/cfg"))
        self.assertEqual(args[args.index("--impersonate-service-account") + 1], sa)
        self.assertNotIn("--service-account", args)

    def test_authorize_is_impossible_count(self):
        s = settings(mode=logic.MODE_PERSONAL, client_secrets_path="/x/cs.json")
        args = logic.build_core_args(s, "authorize", Path("/cfg"))
        self.assertEqual(args[args.index("--action") + 1], "count")
        self.assertEqual(args[args.index("--search") + 1], logic.AUTHORIZE_SEARCH)

    def test_personal_stdin_selects_readonly(self):
        self.assertEqual(logic.stdin_for_mode(logic.MODE_PERSONAL), "1\n5\n6\n7\n")
        self.assertEqual(logic.stdin_for_mode(logic.MODE_KEYLESS), "")


class ExportScopeTests(unittest.TestCase):
    """Whole-mailbox export: no search/date narrowing, spam+trash included."""

    def test_backup_and_count_export_everything(self):
        for action in ("backup", "count"):
            args = logic.build_core_args(settings(), action, Path("/cfg"))
            self.assertEqual(args[args.index("--search") + 1], "-is:chat")
            self.assertIn("--spam-trash", args)

    def test_authorize_does_not_list_mailbox(self):
        args = logic.build_core_args(settings(), "authorize", Path("/cfg"))
        self.assertEqual(args[args.index("--search") + 1], logic.AUTHORIZE_SEARCH)
        self.assertNotIn("--spam-trash", args)

    def test_old_settings_fields_ignored(self):
        s = GuiSettings.from_dict({
            "email": "user@example.com", "search": "label:重要",
            "use_date_from": True, "date_from": "2025-01-02",
            "use_date_to": True, "date_to": "2025-12-31",
            "include_spam_trash": False})
        self.assertEqual(s.email, "user@example.com")
        for field in ("search", "date_from", "date_to", "include_spam_trash"):
            self.assertNotIn(field, s.to_dict())


class ValidationTests(unittest.TestCase):
    def test_missing_pieces_reported_in_chinese(self):
        problems = logic.validate_settings(GuiSettings(), "backup")
        self.assertTrue(any("邮箱" in p for p in problems))
        self.assertTrue(any("保存目录" in p for p in problems))
        self.assertTrue(any("client_secrets" in p for p in problems))

    def test_keyless_sa_format(self):
        s = settings(mode=logic.MODE_KEYLESS, impersonate_service_account="not-an-sa")
        problems = logic.validate_settings(s, "count")
        self.assertTrue(any("服务账号邮箱" in p for p in problems))


class ProgressTests(unittest.TestCase):
    def test_backup_flow(self):
        p = logic.Progress()
        for line in [
            "Got 1200 Message IDs",
            "GYB needs to examine 1200 messages",
            "GYB already has a backup of 1000 messages",
            "GYB needs to backup 200 messages",
            "backed up 100 of 200 messages",
        ]:
            self.assertTrue(logic.parse_progress_line(line, p), line)
        self.assertEqual((p.total, p.already, p.backed_up, p.to_backup),
                         (1200, 1000, 100, 200))
        self.assertEqual(p.percent, 50)

    def test_count_result(self):
        p = logic.Progress()
        self.assertTrue(logic.parse_progress_line("user@example.com,4321", p))
        self.assertEqual(p.count_result, 4321)
        self.assertEqual(p.percent, 100)

    def test_unrelated_line(self):
        self.assertFalse(logic.parse_progress_line("hello", logic.Progress()))


class ClassifyTests(unittest.TestCase):
    def test_invalid_grant_personal_reauthorize(self):
        e = logic.classify_error("RefreshError: invalid_grant", 18, logic.MODE_PERSONAL)
        self.assertEqual(e.kind, "token_expired")
        self.assertIn("reauthorize", e.actions)

    def test_dwd_offers_admin_console_and_values(self):
        e = logic.classify_error(
            "unauthorized_client: Client is unauthorized to retrieve access tokens",
            5, logic.MODE_SERVICE_ACCOUNT,
            service_account_client_id="123456789")
        self.assertEqual(e.kind, "dwd_not_authorized")
        self.assertIn("open_admin_console", e.actions)
        self.assertIn(("客户端 ID", "123456789"), e.detail_values)

    def test_signjwt_offers_iam_console(self):
        e = logic.classify_error(
            "Permission 'iam.serviceAccounts.signJwt' denied", 5, logic.MODE_KEYLESS,
            service_account_email="backup@proj.iam.gserviceaccount.com")
        self.assertEqual(e.kind, "signjwt_missing")
        self.assertIn("open_iam_console", e.actions)

    def test_insufficient_scope(self):
        e = logic.classify_error(
            "403 insufficientPermissions", 1, logic.MODE_PERSONAL)
        self.assertEqual(e.kind, "insufficient_scope")

    def test_missing_client_secrets_exit_code(self):
        e = logic.classify_error("Please configure a project", 14, logic.MODE_PERSONAL)
        self.assertEqual(e.kind, "missing_client_secrets")
        self.assertIn("open_auth_page", e.actions)

    def test_network_points_to_settings(self):
        e = logic.classify_error("ServerNotFoundError", 4, logic.MODE_PERSONAL)
        self.assertEqual(e.kind, "network")
        self.assertIn("open_settings", e.actions)


class SettingsTests(unittest.TestCase):
    def test_roundtrip_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = settings(mode=logic.MODE_KEYLESS,
                         impersonate_service_account="b@p.iam.gserviceaccount.com",
                         proxy_type="socks5", proxy_host="127.0.0.1", proxy_port=1080)
            path = logic.save_settings(s, Path(tmp))
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("password", text.lower())
            self.assertNotIn("token", text.lower())
            loaded = logic.load_settings(Path(tmp))
            self.assertEqual(loaded.email, "user@example.com")
            self.assertEqual(loaded.proxy_port, 1080)

    def test_proxy_env(self):
        s = settings(proxy_type="http", proxy_host="127.0.0.1", proxy_port=8080,
                     proxy_username="u")
        env = logic.proxy_env(s, "p@ss")
        self.assertEqual(env["HTTPS_PROXY"], "http://u:p%40ss@127.0.0.1:8080")
        self.assertEqual(logic.proxy_env(settings()), {})


if __name__ == "__main__":
    unittest.main()
