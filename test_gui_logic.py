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


class QuotaGuiTests(unittest.TestCase):
    def test_quota_args_passed_to_core(self):
        s = settings(quota_profile=logic.QUOTA_PROFILE_LEGACY,
                     quota_target_percent=90)
        args = logic.build_core_args(s, "backup", Path("/cfg"))
        self.assertEqual(args[args.index("--quota-profile") + 1], "legacy")
        self.assertEqual(
            args[args.index("--quota-target-percent") + 1], "90")
        self.assertIn("--fast-incremental", args)
        self.assertNotIn("--quota-units-per-minute", args)

    def test_custom_quota_args(self):
        s = settings(quota_profile=logic.QUOTA_PROFILE_CUSTOM,
                     quota_units_per_minute=12000)
        args = logic.build_core_args(s, "count", Path("/cfg"))
        self.assertEqual(
            args[args.index("--quota-units-per-minute") + 1], "12000")

    def test_status_line_parsing(self):
        line = ('GYB-STATUS {"type": "quota", "state": "waiting", '
                '"used_window": 4320, "limit": 6000, "target_limit": 4800, '
                '"percent": 72.0, "remaining_units": 1680, '
                '"remaining_messages": 28, "total_units": 9000, '
                '"total_calls": 150, "wait_seconds": 12.5}')
        p = logic.Progress()
        self.assertTrue(logic.parse_progress_line(line, p))
        self.assertEqual(p.quota.used_window, 4320)
        self.assertEqual(p.quota.remaining_messages, 28)
        self.assertTrue(p.quota.waiting)
        self.assertIsNone(logic.parse_status_line("hello"))

    def test_retry_line_keeps_usage(self):
        p = logic.Progress()
        logic.parse_progress_line(
            'GYB-STATUS {"type": "quota", "state": "ok", '
            '"used_window": 4320, "limit": 6000, "percent": 72.0, '
            '"remaining_units": 1680, "remaining_messages": 28}', p)
        logic.parse_progress_line(
            'GYB-STATUS {"type": "retry", "state": "rate_limited", '
            '"reason": "userRateLimitExceeded", "wait_seconds": 30}', p)
        self.assertEqual(p.quota.state, "rate_limited")
        self.assertEqual(p.quota.used_window, 4320)
        self.assertEqual(p.quota.wait_seconds, 30)

    def test_rate_and_eta(self):
        samples = [(0.0, 0), (60.0, 80)]
        self.assertEqual(logic.messages_per_minute(samples, now=60.0), 80)
        quota = logic.QuotaStatus(target_limit=4800, cost_per_message=60)
        # quota bound: 80/min -> 800 messages = 600s
        self.assertEqual(logic.eta_seconds(800, 80.0, quota), 600.0)
        self.assertEqual(logic.format_duration(600), "约 10 分钟")
        self.assertEqual(logic.format_duration(3720), "约 1 小时 2 分")

    def test_daily_limit_classification(self):
        e = logic.classify_error("403 dailyLimitExceeded", 21,
                                 logic.MODE_PERSONAL)
        self.assertEqual(e.kind, "daily_limit")
        self.assertNotIn("reauthorize", e.actions)
        e = logic.classify_error("GYB backup incomplete", 20,
                                 logic.MODE_PERSONAL)
        self.assertEqual(e.kind, "incomplete")


class ExportStateTests(unittest.TestCase):
    def test_state_roundtrip_and_unfinished_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = logic.ExportState(
                email="user@example.com", total=1000,
                already_exported=400, downloaded=200,
                status="interrupted")
            logic.save_export_state(tmp, state)
            loaded = logic.load_export_state(tmp)
            self.assertEqual(loaded.exported, 600)
            self.assertEqual(loaded.remaining, 400)
            self.assertTrue(loaded.unfinished)
            found = logic.detect_unfinished(tmp, "user@example.com")
            self.assertIsNotNone(found)
            self.assertIn("还差 400 封", found.reconcile_text())
            # Different account in same folder is not offered as resume.
            self.assertIsNone(logic.detect_unfinished(tmp, "other@x.com"))

    def test_completed_state_not_unfinished(self):
        with tempfile.TemporaryDirectory() as tmp:
            logic.save_export_state(tmp, logic.ExportState(
                email="user@example.com", total=100,
                already_exported=60, downloaded=40, status="completed"))
            self.assertIsNone(
                logic.detect_unfinished(tmp, "user@example.com"))

    def test_missing_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(logic.load_export_state(tmp))
            self.assertIsNone(logic.detect_unfinished(tmp))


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
