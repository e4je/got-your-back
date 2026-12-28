import io
import os
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gyb
import gyb_remember as remember

SA = "email-export@email-export-518914.iam.gserviceaccount.com"
OTHER_SA = "backup@other-project.iam.gserviceaccount.com"


def fake_protect(data: bytes) -> bytes:
    return b"ENC" + data[::-1]


def fake_unprotect(data: bytes) -> bytes:
    if not data.startswith(b"ENC"):
        raise OSError("bad blob")
    return data[3:][::-1]


class RememberStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def save(self, sa=SA):
        return remember.save_login(
            self.dir, refresh_token="secret-refresh-token",
            operator_email="He@Riniba.top", service_account=sa,
            protector=fake_protect)

    def test_round_trip_and_no_plaintext(self):
        self.assertTrue(self.save())
        raw = remember.login_path(self.dir).read_bytes()
        self.assertNotIn(b"secret-refresh-token", raw)
        record = remember.load_login(self.dir, fake_unprotect)
        self.assertEqual(record["refresh_token"], "secret-refresh-token")
        self.assertEqual(record["operator_email"], "he@riniba.top")
        self.assertEqual(record["project"], "email-export-518914")
        self.assertTrue(remember.binding_matches(record, SA))
        self.assertFalse(remember.binding_matches(record, OTHER_SA))

    def test_status_never_exposes_token(self):
        self.save()
        status = remember.login_status(self.dir, fake_unprotect)
        self.assertEqual(status["operator_email"], "he@riniba.top")
        self.assertNotIn("refresh_token", status)

    def test_clear(self):
        self.save()
        self.assertTrue(remember.clear_login(self.dir))
        self.assertIsNone(remember.load_login(self.dir, fake_unprotect))
        self.assertFalse(remember.clear_login(self.dir))

    def test_decrypt_failure_is_no_login(self):
        remember.login_path(self.dir).write_bytes(b"garbage")
        self.assertIsNone(remember.load_login(self.dir, fake_unprotect))
        self.save()
        def boom(_):
            raise OSError("foreign user")
        self.assertIsNone(remember.load_login(self.dir, boom))

    def test_unsupported_platform_does_not_persist(self):
        with patch.object(remember.sys, "platform", "linux"):
            self.assertFalse(remember.save_login(
                self.dir, refresh_token="t", operator_email="a@b.c",
                service_account=SA))
            self.assertIsNone(remember.load_login(self.dir))
        self.assertFalse(remember.login_path(self.dir).exists())


class RememberedSourceTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.record = {"refresh_token": "tok", "operator_email": "he@riniba.top",
                       "service_account": SA,
                       "project": "email-export-518914"}
        self.notes = []

    def call(self):
        with patch.object(gyb, "_createHttpObj", return_value=Mock()):
            return self._call()

    def _call(self):
        return gyb.getCloudCredentials(
            None, renewable=True, remember_dir=self.dir,
            service_account=SA, notify=self.notes.append)

    def test_reuse_skips_browser(self):
        creds = Mock()
        with patch.object(remember, "load_login", return_value=self.record), \
             patch("google.oauth2.credentials.Credentials",
                   return_value=creds), \
             patch.object(gyb, "_run_oauth_flow") as flow:
            self.assertIs(self.call(), creds)
            flow.assert_not_called()
        creds.refresh.assert_called_once()
        self.assertTrue(any("记住的登录" in n for n in self.notes))
        self.assertFalse(any("tok" == n for n in self.notes))

    def test_invalid_grant_clears_and_uses_browser(self):
        creds = Mock()
        from google.auth.exceptions import RefreshError
        creds.refresh.side_effect = RefreshError(
            "invalid_grant: revoked", {"error": "invalid_grant"})
        fresh = Mock(refresh_token="new-tok", id_token=None)
        with patch.object(remember, "load_login", return_value=self.record), \
             patch.object(remember, "clear_login") as clear, \
             patch.object(remember, "save_login", return_value=True) as save, \
             patch("google.oauth2.credentials.Credentials",
                   return_value=creds), \
             patch.object(gyb, "_run_oauth_flow", return_value=fresh) as flow:
            self.assertIs(self.call(), fresh)
            flow.assert_called_once()
        clear.assert_called_once_with(self.dir)
        save.assert_called_once()
        # No 'email' scope (Google does not grant it; refresh warned).
        scopes = flow.call_args.args[2]
        self.assertNotIn("email", scopes)
        self.assertIn("openid", scopes)
        self.assertEqual(save.call_args.kwargs["operator_email"],
                         "he@riniba.top")
        self.assertTrue(any("已失效" in n for n in self.notes))

    def test_transport_error_mentioning_invalid_grant_keeps_login(self):
        # A proxy/TLS error whose text contains the phrase must not
        # clear the saved login; only a real OAuth response may.
        creds = Mock()
        creds.refresh.side_effect = ConnectionResetError(
            "proxy said invalid_grant while resetting")
        with patch.object(remember, "load_login", return_value=self.record), \
             patch.object(remember, "clear_login") as clear, \
             patch("google.oauth2.credentials.Credentials", return_value=creds), \
             patch.object(gyb, "_run_oauth_flow") as flow, \
             self.assertRaises(gyb.LoginRefreshError):
            self.call()
        clear.assert_not_called()
        flow.assert_not_called()

    def test_binding_mismatch_uses_browser_without_clearing(self):
        record = dict(self.record, service_account=OTHER_SA,
                      project="other-project")
        fresh = Mock(refresh_token="new-tok", id_token=None)
        with patch.object(remember, "load_login", return_value=record), \
             patch.object(remember, "clear_login") as clear, \
             patch.object(remember, "save_login", return_value=True), \
             patch.object(gyb, "_run_oauth_flow", return_value=fresh):
            self.assertIs(self.call(), fresh)
        clear.assert_not_called()
        self.assertTrue(any("不匹配" in n for n in self.notes))

    def test_network_failure_keeps_stored_login(self):
        creds = Mock()
        creds.refresh.side_effect = TimeoutError("ConnectTimeout private-api-data")
        with patch.object(remember, "load_login", return_value=self.record), \
             patch.object(remember, "clear_login") as clear, \
             patch("google.oauth2.credentials.Credentials", return_value=creds), \
             patch.object(gyb, "_run_oauth_flow") as flow, \
             self.assertRaises(gyb.LoginRefreshError) as raised:
            self.call()
        # Safe category only; the exception text must not leak.
        self.assertEqual(raised.exception.reason, "连接超时")
        self.assertNotIn("private-api-data", str(raised.exception))
        clear.assert_not_called()
        flow.assert_not_called()
        self.assertFalse(self.notes)


class RememberGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 GUI dependency not installed")
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_switch_default_on_and_logout_clears(self):
        import os
        from unittest.mock import patch as mpatch
        folder = tempfile.mkdtemp()
        with mpatch.dict(os.environ, GYB_GUI_CONFIG_DIR=folder):
            from gyb_gui import MainWindow
            window = MainWindow()
            try:
                self.assertTrue(window.remember_login_check.isChecked())
                self.assertIn("未记住登录", window.remember_status_label.text()
                              ) if remember.supported() else self.assertIn(
                                  "不支持记住登录",
                                  window.remember_status_label.text())
                blob = remember.login_path(folder)
                blob.write_bytes(b"stored")
                window._refresh_auth_status()
                window.logout_button.setEnabled(True)
                window._logout()
                self.assertFalse(blob.exists())
                blob.write_bytes(b"stored")
                window.remember_login_check.setChecked(False)
                self.assertFalse(blob.exists())
                self.assertFalse(window.settings.remember_login)
            finally:
                window.close()


class UnifiedAuthTests(unittest.TestCase):
    def test_require_remembered_never_opens_browser(self):
        with patch.object(remember, "load_login", return_value=None), \
             patch.object(gyb, "_run_oauth_flow") as flow:
            with self.assertRaises(gyb.LoginRequiredError):
                gyb.getCloudCredentials(
                    None, renewable=True, remember_dir="/tmp/x",
                    service_account=SA, require_remembered=True,
                    notify=lambda m: None)
            flow.assert_not_called()

    def test_all_modules_share_remembered_source(self):
        import gyb_gui_logic as logic
        base = dict(email="he@riniba.top", local_folder="/tmp/b",
                    mode=logic.MODE_KEYLESS,
                    impersonate_service_account=SA)
        for action in ("count", "backup"):
            args = logic.build_core_args(
                logic.GuiSettings(**base), action, Path("/tmp/cfg"))
            self.assertIn("--remember-operator-login", args)
            self.assertIn("--require-remembered-login", args)
        args = logic.build_core_args(
            logic.GuiSettings(**base), "authorize", Path("/tmp/cfg"))
        self.assertIn("--remember-operator-login", args)
        self.assertNotIn("--require-remembered-login", args)
        error = logic.classify_error("[login_required] x", 23,
                                     logic.MODE_KEYLESS)
        self.assertEqual(error.kind, "login_required")
        self.assertEqual(error.actions, ["open_auth_page"])

    def test_batch_login_requires_remembered(self):
        import gyb_batch_core
        import gyb_gui_logic as logic
        session = gyb_batch_core.Session(lambda *a, **k: None)
        settings = logic.GuiSettings(
            mode=logic.MODE_KEYLESS, impersonate_service_account=SA)
        with patch.object(gyb, "getCloudCredentials",
                          side_effect=gyb.LoginRequiredError("x")) as get:
            with self.assertRaises(gyb_batch_core.LoginRequired):
                session.login(settings, "he@riniba.top", "/tmp/cfg")
        self.assertTrue(get.call_args.kwargs["require_remembered"])

    def test_authorization_does_not_require_any_target_mailbox(self):
        import gyb_gui_logic as logic
        settings = logic.GuiSettings(mode=logic.MODE_KEYLESS, impersonate_service_account=SA)
        self.assertEqual(logic.validate_settings(settings, "authorize"), [])
        self.assertTrue(logic.validate_settings(settings, "count"))
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(gyb, "options", None, create=True), \
                patch.object(remember, "supported", return_value=True), \
                patch.object(gyb, "getCloudCredentials") as login, \
                patch.object(gyb, "buildGAPIServiceObject") as gmail:
            gyb.main(logic.build_core_args(settings, "authorize", Path(tmp)))
            login.assert_called_once_with(None, renewable=True, local_server=True,
                                          remember_dir=tmp, service_account=SA)
            gmail.assert_not_called()

    def test_missing_or_unsavable_login_never_reports_success(self):
        import gyb_gui_logic as logic
        settings = logic.GuiSettings(mode=logic.MODE_KEYLESS, email="a@example.org",
                                     impersonate_service_account=SA)
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GYB_GUI="1"), \
                patch.object(gyb, "options", None, create=True), \
                patch.object(remember, "supported", return_value=True), \
                patch.object(remember, "_protect", side_effect=OSError("DPAPI private")), \
                redirect_stdout(output), redirect_stderr(output), \
                patch.object(gyb, "_run_oauth_flow",
                             return_value=Mock(refresh_token="secret-token", id_token=None)) as login:
            for action, code in [("authorize", 24), ("count", 23)]:
                with self.assertRaises(SystemExit) as exc:
                    gyb.main(logic.build_core_args(settings, action, Path(tmp)))
                self.assertEqual(exc.exception.code, code)
            login.assert_called_once()
            self.assertTrue(login.call_args.kwargs["local_server"])
            self.assertFalse(remember.login_path(tmp).exists())
        self.assertNotIn("secret-token", output.getvalue())
        self.assertNotIn("DPAPI private", output.getvalue())

    def test_personal_tasks_cannot_open_browser_or_save_plaintext(self):
        import gyb_gui_logic as logic
        settings = logic.GuiSettings(mode=logic.MODE_PERSONAL, email="a@example.org")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GYB_GUI="1"), \
                patch.object(gyb, "options", None, create=True), \
                patch.object(gyb, "_run_oauth_flow") as login, \
                patch.object(remember, "supported", return_value=True), \
                patch.object(remember, "_protect", fake_protect), \
                patch.object(remember, "_unprotect", fake_unprotect), \
                patch.object(gyb, "_decodeIdToken", return_value={"iss": "accounts.google.com"}), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as exc:
                gyb.main(logic.build_core_args(settings, "count", Path(tmp)))
            self.assertEqual(exc.exception.code, 23)
            login.assert_not_called()
            creds = Mock(token="secret-access", refresh_token="secret-refresh",
                         id_token="secret-id", client_id="public", client_secret="secret-client",
                         token_uri="https://oauth2.googleapis.com/token", expiry=datetime(2027, 1, 1))
            gyb.writeCredentials(creds)
            cfg = Path(tmp) / "a@example.org.cfg"
            self.assertNotIn(b"secret-", cfg.read_bytes())
            self.assertTrue(logic.credential_matches_client(Path(tmp), settings.email, "public"))
            self.assertEqual(gyb.getOauth2TxtStorageCredentials().refresh_token, "secret-refresh")
            old = cfg.read_bytes()
            with patch.object(remember, "_protect", side_effect=OSError), \
                    self.assertRaises(gyb.LoginStorageError):
                gyb.writeCredentials(creds)
            self.assertEqual(cfg.read_bytes(), old)

    def test_batch_rechecks_login_between_commands_and_keeps_transient_errors_distinct(self):
        import gyb_batch_core as core
        import gyb_gui_logic as logic
        settings = logic.GuiSettings(mode=logic.MODE_KEYLESS, impersonate_service_account=SA)
        events = []
        session = core.Session(lambda event, **kw: events.append((event, kw)))
        self.addCleanup(session.pool.shutdown)
        command = dict(settings=settings.to_dict(), action="directory", admin="admin@example.org",
                       config_dir="/unused")
        with patch.object(gyb, "getCloudCredentials",
                          side_effect=[Mock(), gyb.LoginRefreshError(), gyb.LoginRequiredError()]), \
                patch.object(session, "inventory", return_value="OK") as inventory:
            session.execute(command)
            session.execute(command)
            session.execute(command)
            inventory.assert_called_once()
        ok, transient, revoked = [kw for name, kw in events if name == "end"]
        self.assertTrue(ok["authorized"])
        self.assertIn("网络", transient["message"])
        self.assertFalse(transient["login_required"])
        self.assertTrue(revoked["login_required"])
        self.assertIsNone(session.operator)

    def test_sensitive_oauth_failure_never_reaches_core_output(self):
        import gyb_gui_logic as logic
        settings = logic.GuiSettings(mode=logic.MODE_KEYLESS, impersonate_service_account=SA)
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GYB_GUI="1"), \
                patch.object(gyb, "options", None, create=True), \
                patch.object(remember, "supported", return_value=True), \
                patch.object(gyb, "_run_oauth_flow", side_effect=ValueError("private-callback")), \
                redirect_stdout(out), redirect_stderr(out), self.assertRaises(SystemExit):
            gyb.main(logic.build_core_args(settings, "authorize", Path(tmp)))
        self.assertNotIn("private-callback", out.getvalue())


if __name__ == "__main__":
    unittest.main()


class RefreshScopeAndClassificationTests(unittest.TestCase):
    def test_operator_refresh_omits_scope(self):
        creds = remember.operator_credentials(
            {"refresh_token": "rt", "operator_email": "op@example.com"})
        self.assertIsNone(creds.scopes)

    def test_oauth_refresh_error_not_reported_as_network(self):
        import gyb
        from google.auth.exceptions import RefreshError
        for text, needle in (
                ("invalid_scope: secret", "授权范围"),
                ("invalid_client: secret", "OAuth 客户端"),
                ("invalid_grant invalid_rapt secret", "重新验证")):
            reason = gyb.transport_failure_reason(RefreshError(text))
            self.assertIn(needle, reason)
            self.assertNotIn("secret", reason)

    def test_html_401_does_not_clear_login(self):
        import gyb
        from google.auth.exceptions import RefreshError
        exc = RefreshError("<html>401 Forbidden</html>")
        self.assertFalse(gyb.oauth_login_invalid(exc))
        self.assertFalse(gyb.login_expired(exc))
