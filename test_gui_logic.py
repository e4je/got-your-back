"""Headless tests for the GUI's pure logic (no display, no network)."""

import json
import os
import stat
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
        self.assertEqual(args[args.index("--config-folder") + 1], str(Path("/cfg")))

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
            self.assertIn("--search=-is:chat", args)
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

    def test_wrong_backup_folder_is_not_an_auth_or_network_error(self):
        for message, code, kind in (
                ("This backup folder should only be used with the original account", 5, "folder_mismatch"),
                ("This database schema is too old", 4, "database_version")):
            self.assertEqual(logic.classify_error(message, code, logic.MODE_KEYLESS).kind, kind)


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

    def test_pasted_proxy_url_is_not_saved_on_window_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = logic.save_settings(settings(proxy_host="http://a:private@host"), Path(tmp))
            self.assertNotIn("private", path.read_text(encoding="utf-8"))

    def test_credential_filename_cannot_escape_config_directory(self):
        for email in ("../person@domain.com", "C:\\user@domain.com", "/home/user@domain.com"):
            self.assertTrue(logic.validate_settings(settings(email=email), "authorize", True))
            self.assertEqual(logic.default_backup_folder(email), logic.default_backup_folder(""))


class EmbeddedClientTests(unittest.TestCase):
    """Built-in OAuth client: resolution order, staging, switching."""

    def write_client(self, folder, name, client_id):
        path = Path(folder) / name
        path.write_text(json.dumps({"installed": {
            "client_id": client_id,
            "client_secret": "fake-secret-for-tests",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }}), encoding="utf-8")
        return path

    def test_resolution_order_custom_over_embedded_over_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            embedded = self.write_client(
                tmp, "embedded_client_secrets.json", "embedded-id")
            custom = self.write_client(tmp, "mine.json", "custom-id")
            r = logic.resolve_client_secrets(str(custom), embedded)
            self.assertEqual((r.source, r.client_id),
                             (logic.CLIENT_SOURCE_CUSTOM, "custom-id"))
            r = logic.resolve_client_secrets("", embedded)
            self.assertEqual((r.source, r.client_id),
                             (logic.CLIENT_SOURCE_EMBEDDED, "embedded-id"))
            r = logic.resolve_client_secrets(
                "", Path(tmp) / "absent.json", detect_embedded=False)
            self.assertEqual(r.source, logic.CLIENT_SOURCE_NONE)
            self.assertFalse(r.available)
            self.assertEqual(r.error, "")

    def test_broken_custom_does_not_fall_back_to_embedded(self):
        with tempfile.TemporaryDirectory() as tmp:
            embedded = self.write_client(
                tmp, "embedded_client_secrets.json", "embedded-id")
            r = logic.resolve_client_secrets(
                str(Path(tmp) / "missing.json"), embedded)
            self.assertFalse(r.available)
            self.assertIn("不存在", r.error)

    def test_parse_rejects_bad_files_with_chinese_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = {
                "not-json.json": "{oops",
                "web.json": json.dumps({"web": {"client_id": "x",
                                                 "client_secret": "y"}}),
                "no-secret.json": json.dumps(
                    {"installed": {"client_id": "x"}}),
                "no-id.json": json.dumps(
                    {"installed": {"client_secret": "y"}}),
                "empty.json": json.dumps({"installed": {
                    "client_id": " ", "client_secret": "y"}}),
            }
            for name, text in cases.items():
                path = Path(tmp) / name
                path.write_text(text, encoding="utf-8")
                client_id, error = logic.parse_client_secrets(path)
                self.assertEqual(client_id, "", name)
                self.assertTrue(error, name)
                self.assertNotIn("fake-secret", error)
            _, error = logic.parse_client_secrets(Path(tmp) / "web.json")
            self.assertIn("桌面应用", error)

    def test_stage_embedded_copies_to_config_with_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            embedded = self.write_client(
                tmp, "embedded_client_secrets.json", "embedded-id")
            config = Path(tmp) / "config"
            result = logic.stage_client_secrets("", config, embedded)
            self.assertTrue(result.staged)
            self.assertFalse(result.changed_client)
            staged = config / "client_secrets.json"
            self.assertEqual(staged.read_bytes(), embedded.read_bytes())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
            marker = json.loads(
                (config / logic.CLIENT_SECRETS_SOURCE_FILENAME)
                .read_text(encoding="utf-8"))
            self.assertEqual(marker["source"], logic.CLIENT_SOURCE_EMBEDDED)
            self.assertEqual(marker["client_id"], "embedded-id")
            self.assertNotIn("fake-secret", json.dumps(marker))
            # Second stage is a no-op and keeps the same copy.
            again = logic.stage_client_secrets("", config, embedded)
            self.assertTrue(again.staged)
            self.assertFalse(again.changed_client)

    def test_switching_client_invalidates_old_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            embedded = self.write_client(
                tmp, "embedded_client_secrets.json", "embedded-id")
            custom = self.write_client(tmp, "mine.json", "custom-id")
            config = Path(tmp) / "config"
            logic.stage_client_secrets("", config, embedded)
            cfg = config / "user@example.com.cfg"
            cfg.write_text(json.dumps({
                "client_id": "embedded-id", "refresh_token": "fake"}),
                encoding="utf-8")
            self.assertTrue(logic.credential_matches_client(
                config, "user@example.com", "embedded-id"))
            # Switch to the user's own client: staged copy updates and the
            # authorization bound to the embedded client is invalidated.
            result = logic.stage_client_secrets(str(custom), config, embedded)
            self.assertTrue(result.changed_client)
            self.assertEqual(result.invalidated_credentials, [cfg.name])
            self.assertFalse(cfg.exists())
            renamed = list(config.glob("*.cfg.invalid-*"))
            self.assertEqual(len(renamed), 1)
            staged_id, _ = logic.parse_client_secrets(
                config / "client_secrets.json")
            self.assertEqual(staged_id, "custom-id")
            # Re-authorize under the custom client, then switch back by
            # clearing the custom path: same invalidation in reverse.
            cfg.write_text(json.dumps({
                "client_id": "custom-id", "refresh_token": "fake"}),
                encoding="utf-8")
            result = logic.stage_client_secrets("", config, embedded)
            self.assertTrue(result.changed_client)
            self.assertEqual(result.invalidated_credentials, [cfg.name])
            staged_id, _ = logic.parse_client_secrets(
                config / "client_secrets.json")
            self.assertEqual(staged_id, "embedded-id")

    def test_same_client_switch_keeps_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            embedded = self.write_client(
                tmp, "embedded_client_secrets.json", "same-id")
            custom = self.write_client(tmp, "mine.json", "same-id")
            config = Path(tmp) / "config"
            logic.stage_client_secrets("", config, embedded)
            cfg = config / "user@example.com.cfg"
            cfg.write_text(json.dumps({"client_id": "same-id"}),
                           encoding="utf-8")
            result = logic.stage_client_secrets(str(custom), config, embedded)
            self.assertFalse(result.changed_client)
            self.assertEqual(result.invalidated_credentials, [])
            self.assertTrue(cfg.exists())

    def test_upstream_shortened_client_id_keeps_personal_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            embedded = self.write_client(
                tmp, "embedded_client_secrets.json", "same-id.apps.googleusercontent.com")
            cfg = Path(tmp) / "user@example.com.cfg"
            cfg.write_text(json.dumps({"client_id": "same-id"}), encoding="utf-8")
            result = logic.stage_client_secrets("", Path(tmp), embedded)
            self.assertFalse(result.invalidated_credentials)
            self.assertTrue(logic.credential_matches_client(
                Path(tmp), "user@example.com", "same-id.apps.googleusercontent.com"))

    def test_validate_personal_with_and_without_embedded(self):
        s = settings(mode=logic.MODE_PERSONAL, client_secrets_path="")
        self.assertEqual(
            logic.validate_settings(s, "backup", embedded_available=True),
            [])
        problems = logic.validate_settings(
            s, "backup", embedded_available=False)
        self.assertTrue(any("未内置" in p for p in problems))

    def test_validate_bad_custom_file_reports_chinese_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{}", encoding="utf-8")
            s = settings(mode=logic.MODE_PERSONAL,
                         client_secrets_path=str(bad))
            problems = logic.validate_settings(
                s, "backup", embedded_available=True)
            self.assertTrue(any("不可用" in p for p in problems))

    def test_spec_bundles_embedded_only_when_present(self):
        spec = (Path(__file__).parent / "gyb_gui.spec").read_text(
            encoding="utf-8")
        self.assertIn('os.path.isfile("embedded_client_secrets.json")', spec)
        gitignore = (Path(__file__).parent / ".gitignore").read_text(
            encoding="utf-8")
        self.assertIn("embedded_client_secrets.json", gitignore)


if __name__ == "__main__":
    unittest.main()


class ProxyProbeTests(unittest.TestCase):
    def test_all_google_hosts_probed_separately(self):
        from unittest.mock import patch
        settings = logic.GuiSettings(proxy_type="http", proxy_host="127.0.0.1",
                                     proxy_port=11808)
        seen = []

        def fake(proxy, target, timeout):
            self.assertEqual((proxy.proxy_host, proxy.proxy_port), ("127.0.0.1", 11808))
            seen.append(target)
            ok = target != "admin.googleapis.com"
            return ok, "" if ok else "代理拒绝连接"

        with patch.object(logic, "_proxy_connect_ok", side_effect=fake):
            ok, message = logic.test_proxy(settings)
        self.assertFalse(ok)
        self.assertEqual(seen, ["gmail.googleapis.com",
                                "admin.googleapis.com",
                                "iamcredentials.googleapis.com",
                                "oauth2.googleapis.com"])
        self.assertIn("admin.googleapis.com：不可达", message)
        self.assertIn("gmail.googleapis.com：可达", message)
        with patch.object(logic, "_proxy_connect_ok", return_value=(True, "")):
            ok, message = logic.test_proxy(settings)
        self.assertTrue(ok)
        self.assertIn("四个接口均连通", message)

    def test_proxy_auth_and_tls_failures_do_not_reveal_secrets(self):
        import httplib2
        import socks
        import ssl
        from unittest.mock import patch
        self.assertIsNone(logic.decode_proxy_info(None))
        for kind, code in (("http", socks.HTTP), ("socks5", socks.SOCKS5)):
            settings = logic.GuiSettings(proxy_type=kind, proxy_host="127.0.0.1",
                                         proxy_port=1080, proxy_username="u@example.org")
            password = "p@ss:%40"
            with patch.object(httplib2, "HTTPSConnectionWithTimeout") as factory:
                connection = factory.return_value
                connection.connect.side_effect = [None, ssl.SSLError(password), None, None]
                ok, message = logic.test_proxy(settings, proxy_password=password)
            self.assertFalse(ok)
            self.assertIn("admin.googleapis.com：不可达", message)
            self.assertIn("iamcredentials.googleapis.com：可达", message)
            self.assertNotIn(password, message)
            self.assertNotIn("u@example.org", message)
            self.assertEqual(connection.close.call_count, 4)
            self.assertTrue(factory.call_args.kwargs["ca_certs"].endswith("cacerts.pem"))
            proxy = factory.call_args.kwargs["proxy_info"]
            self.assertEqual(proxy.proxy_type, code)
            self.assertEqual(proxy.proxy_user, "u@example.org")
            self.assertEqual(proxy.proxy_pass, password)

    def test_wrong_proxy_type_is_named_when_other_protocol_answers(self):
        # 2026-12-27 field case: HTTP selected for 127.0.0.1:11808, all
        # three hosts unreachable, browser fine via another route. The
        # message must say the port speaks SOCKS5, not just "unreachable".
        import socks
        from unittest.mock import patch
        settings = logic.GuiSettings(proxy_type="http", proxy_host="127.0.0.1",
                                     proxy_port=11808)

        def fake(proxy, target, timeout):
            if proxy.proxy_type == socks.SOCKS5:
                return True, ""
            return False, "代理拒绝连接"

        with patch.object(logic, "_proxy_connect_ok", side_effect=fake):
            ok, message = logic.test_proxy(settings)
        self.assertFalse(ok)
        self.assertIn("不可达（代理拒绝连接）", message)
        self.assertIn("这个端口实际是 SOCKS5 代理", message)
        self.assertIn("把代理类型改成 SOCKS5", message)

    def test_failure_reasons_classified_without_exception_text(self):
        import socket
        import ssl
        import socks
        cases = [
            (ConnectionRefusedError("secret"), "连不上代理端口"),
            (socks.ProxyConnectionError("secret"), "连不上代理端口"),
            (socks.HTTPError("403: secret"), "代理拒绝连接（CONNECT 403）"),
            (FileNotFoundError("secret"), "本地证书文件缺失"),
            (ssl.SSLCertVerificationError("secret"), "TLS 证书验证失败"),
            (ssl.SSLError("secret"), "TLS 握手失败"),
            (socket.timeout("secret"), "连接超时"),
        ]
        for exc, expected in cases:
            self.assertEqual(logic._proxy_failure_reason(exc), expected)

    def test_missing_ca_bundle_is_classified_not_raised(self):
        # Frozen-exe field case: httplib2's default CA path dangled
        # (certifi data not shipped) and connection construction raised
        # FileNotFoundError before any network I/O, killing the probe
        # thread.  It must surface as a classified unreachable reason.
        import httplib2
        from unittest.mock import patch
        settings = logic.GuiSettings(proxy_type="http", proxy_host="127.0.0.1",
                                     proxy_port=11808)
        with patch.object(httplib2, "HTTPSConnectionWithTimeout",
                          side_effect=FileNotFoundError("secret")):
            ok, message = logic.test_proxy(settings)
        self.assertFalse(ok)
        self.assertIn("不可达（本地证书文件缺失）", message)
        self.assertNotIn("secret", message)

    def test_wrapped_pysocks_connect_code_is_recovered(self):
        # Real PySocks negotiation wraps HTTPError in GeneralProxyError
        # via socket_err; the CONNECT code must survive classification.
        import socks
        for code in (403, 407, 502):
            inner = socks.HTTPError(f"{code}: secret")
            outer = socks.GeneralProxyError("secret", inner)
            self.assertEqual(logic._proxy_failure_reason(outer),
                             f"代理拒绝连接（CONNECT {code}）")
        timeout_inner = TimeoutError("secret")
        outer = socks.GeneralProxyError("secret", timeout_inner)
        self.assertEqual(logic._proxy_failure_reason(outer), "连接超时")

    def test_no_proxy_setting_ignores_environment_proxy(self):
        import os
        from unittest.mock import patch
        settings = logic.GuiSettings(proxy_type="none")
        with patch.dict(os.environ,
                        {"HTTPS_PROXY": "http://127.0.0.1:11111"}):
            self.assertIsNone(logic.gui_proxy_info(settings))

    def test_bundled_ca_certs_and_env(self):
        import os
        from unittest.mock import patch
        ca = logic.bundled_ca_certs()
        self.assertTrue(ca and ca.endswith("cacerts.pem"))
        with patch.dict(os.environ, {}, clear=True):
            logic.ensure_ca_env()
            self.assertEqual(os.environ["HTTPLIB2_CA_CERTS"], ca)
            self.assertEqual(os.environ["SSL_CERT_FILE"], ca)

    def test_invalid_proxy_config_returns_a_safe_result(self):
        for host, port in (("127.0.0.1", 70000), ("127.0.0.1", "abc"),
                           ("user:secret@localhost", 1234)):
            settings = logic.GuiSettings(proxy_type="http", proxy_host=host, proxy_port=port)
            ok, message = logic.test_proxy(settings)
            self.assertFalse(ok)
            self.assertIn("代理", message)
            self.assertNotIn("secret", message)
