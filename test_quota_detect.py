"""Offline tests for Gmail quota detection and its settings page."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import gyb
import gyb_gui_logic as logic
import gyb_quota_detect as detect
import gyb_remember as remember

SA = "email-export@email-export-518914.iam.gserviceaccount.com"
PROJECT = "email-export-518914"
OTHER_SA = "other@email-export-518914.iam.gserviceaccount.com"


class QuotaMatchTests(unittest.TestCase):
    def setUp(self):
        self.limit = {
            "quotaId": "QueriesPerMinutePerUser",
            "quotaDisplayName": "Quota units per minute per user",
            "dimensions": ["user"],
            "refreshInterval": "60s",
            "dimensionsInfos": [{"details": {"value": "6000"}}],
        }
        self.project = {
            "quotaId": "QueriesPerMinutePerProject",
            "quotaDisplayName": "Queries per minute per project",
            "dimensions": ["project"],
            "refreshInterval": "60s",
            "dimensionsInfos": [{"details": {"value": "1200000"}}],
        }

    def test_new_and_legacy(self):
        self.assertEqual(detect.match_quota([self.project, self.limit]),
                         (6000, "QueriesPerMinutePerUser"))
        legacy = {
            "quotaId": "opaque",
            "dimensions": ["userId"],
            "refreshInterval": "1min",
            "metricDisplayName": "Queries per user per minute",
            "details": {"value": "15000"},
        }
        self.assertEqual(detect.match_quota([legacy]), (15000, "opaque"))

    def test_name_only_fallback_and_structured_preference(self):
        partial = {"quotaId": "UnitsPerUserPerMinute", "details": {"value": "9000"}}
        self.assertEqual(detect.match_quota([partial]), (9000, partial["quotaId"]))
        self.assertEqual(detect.match_quota([partial, self.limit]), (6000, self.limit["quotaId"]))

    def test_excludes_project_and_non_minute(self):
        self.assertIsNone(detect.match_quota([self.project]))
        self.assertIsNone(detect.match_quota([dict(self.project, metricDisplayName="Per user")]))
        self.assertIsNone(detect.match_quota([dict(self.limit, refreshInterval="3600s")]))
        no_user = dict(self.project, quotaId="QueriesPerMinute", quotaDisplayName="",
                       dimensions=["userAgent"], dimensionsInfos=self.limit["dimensionsInfos"])
        self.assertIsNone(detect.match_quota([no_user]))
        self.assertIsNone(detect.match_quota([
            dict(no_user, quotaId="QueriesPerUserAgentPerMinute")]))
        self.assertIsNone(detect.match_quota([
            dict(self.limit, quotaId="QueriesPerUserPer100Seconds")]))
        self.assertIsNone(detect.match_quota([{
            "quotaId": "QueriesPerMinutePerUser", "details": {"value": "1200000"}
        }]))

    def test_ambiguous_candidates_and_values(self):
        second = dict(self.limit, quotaId="another",
                      dimensionsInfos=[{"details": {"value": "15000"}}])
        self.assertIsNone(detect.match_quota([self.limit, second]))
        self.limit["dimensionsInfos"].extend(second["dimensionsInfos"])
        self.assertIsNone(detect.match_quota([self.limit]))

    def test_official_variants(self):
        # Official: "Units per minute per user" / per user per project,
        # dimensions may be empty or dict-shaped, default row wins.
        variants = [
            {"quotaId": "UnitsPerMinutePerUserPerProject",
             "quotaDisplayName": "Units per minute per user per project",
             "metric": "gmail.googleapis.com/quota/total_query_cost",
             "dimensions": [], "refreshInterval": "60s",
             "dimensionsInfos": [{"dimensions": {"user": "x"},
                                  "details": {"value": "9000"}},
                                 {"details": {"value": "6000"}}]},
            {"quotaId": "gmail.googleapis.com/units_per_minute_per_user",
             "dimensions": {"user_id": ""}, "refreshInterval": "60.0s",
             "details": {"value": "6000"}},
            {"quotaId": "QueryCostPerMinutePerUser", "dimensions": ["consumer_user"],
             "refreshInterval": "1m", "details": {"value": "6000"}},
        ]
        for info in variants:
            with self.subTest(info=info["quotaId"]):
                self.assertEqual(detect.match_quota([self.project, info])[0], 6000)
        lines = detect.diagnostics_lines(variants)
        self.assertIn("共 3 条", lines[0])
        self.assertIn("UnitsPerMinutePerUserPerProject", lines[1])

    def test_real_cloud_quotas_response(self):
        # Real quotaInfos (2026-12-28, new project): refreshInterval is the
        # bare enum "minute", and the Previous/default rows keep 15000.
        infos = [
            {"quotaId": "defaultPerMinutePerProject",
             "quotaDisplayName": "Previous quota: Units per minute",
             "metric": "gmail.googleapis.com/default", "dimensions": [],
             "refreshInterval": "minute", "details": {"value": "1200000"}},
            {"quotaId": "defaultPerMinutePerUser",
             "quotaDisplayName": "Previous quota: Units per minute per user",
             "metric": "gmail.googleapis.com/default", "dimensions": ["user"],
             "refreshInterval": "minute", "details": {"value": "15000"}},
            {"quotaId": "totalQueryCostPerMinutePerProject",
             "quotaDisplayName": "Units per minute",
             "metric": "gmail.googleapis.com/total_query_cost", "dimensions": [],
             "refreshInterval": "minute", "details": {"value": "1200000"}},
            {"quotaId": "totalQueryCostPerMinutePerUser",
             "quotaDisplayName": "Units per minute per user",
             "metric": "gmail.googleapis.com/total_query_cost",
             "dimensions": ["user"], "refreshInterval": "minute",
             "details": {"value": "6000"}},
        ]
        self.assertEqual(detect.match_quota(infos),
                         (6000, "totalQueryCostPerMinutePerUser"))
        # Legacy project in the retention window: current row reads 15000.
        infos[3] = dict(infos[3], details={"value": "15000"})
        self.assertEqual(detect.match_quota(infos),
                         (15000, "totalQueryCostPerMinutePerUser"))
        for value, profile in ((6000, logic.QUOTA_PROFILE_NEW),
                               (15000, logic.QUOTA_PROFILE_LEGACY),
                               (9000, logic.QUOTA_PROFILE_CUSTOM)):
            result = detect.QuotaDetection(SA, PROJECT, value, "q", 0)
            self.assertEqual(result.profile, profile)

    def test_invalid_dimension_value_never_uses_default(self):
        for value in (None, "bad", "0", "-1", 6000.5, True, str(2**63)):
            with self.subTest(value=value):
                info = dict(self.limit, details={"value": "6000"},
                            dimensionsInfos=[{"details": {"value": value}}])
                self.assertIsNone(detect.match_quota([info]))


def _response(status, body):
    return Mock(status=status), json.dumps(body).encode()


class ProbeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = logic.GuiSettings(mode=logic.MODE_KEYLESS, impersonate_service_account=SA)
        self.record = dict(service_account=SA, project=PROJECT, refresh_token="private-refresh")
        login = patch.object(remember, "load_login", return_value=self.record)
        self.login = login.start()
        self.addCleanup(login.stop)
        self.limit = dict(quotaId="UnitsPerMinutePerUser", details={"value": "8450"})
        self.http = Mock()
        self.mock_http = patch("httplib2.Http", return_value=self.http)
        self.constructor = self.mock_http.start()
        self.addCleanup(self.mock_http.stop)

    def probe(self, *pages):
        # Exercise real google-auth refresh and header handling over a fake transport.
        self.http.request.side_effect = [
            _response(200, dict(access_token="private-access", expires_in=3600)), *pages]
        return detect.detect_quota(self.settings, self.root, proxy_password="proxy:/月@")

    def test_refresh_and_paginated_get_use_same_proxy(self):
        self.settings.proxy_type = "socks5"
        self.settings.proxy_host = "127.0.0.1"
        self.settings.proxy_port = 1080
        self.settings.proxy_username = "user@here"
        token = "a&b/x+z="
        keys = logic.proxy_env(self.settings).keys()
        before = {key: os.environ.get(key) for key in keys}
        result, reason = self.probe(
            _response(200, dict(nextPageToken=token, quotaInfos=[])),
            _response(200, dict(quotaInfos=[self.limit])))
        self.assertEqual(reason, "")
        self.assertEqual((result.project, result.value, result.quota_id),
                         (PROJECT, 8450, self.limit["quotaId"]))
        refresh, first, second = self.http.request.call_args_list
        self.assertEqual(refresh.args[0], "https://oauth2.googleapis.com/token")
        self.assertEqual(refresh.kwargs["method"], "POST")
        body = parse_qs(refresh.kwargs["body"].decode())
        self.assertEqual(body["refresh_token"], ["private-refresh"])
        # Refresh must omit scope: older saved logins may not hold every
        # scope the current version requests (invalid_scope).
        self.assertNotIn("scope", body)
        url = (f"https://cloudquotas.googleapis.com/v1/projects/{PROJECT}/locations/global/"
               "services/gmail.googleapis.com/quotaInfos")
        self.assertEqual(first.args, (url, "GET"))
        self.assertEqual(parse_qs(urlsplit(second.args[0]).query), {"pageToken": [token]})
        for call in (first, second):
            self.assertEqual(call.kwargs["headers"]["authorization"], "Bearer private-access")
        proxy = self.constructor.call_args.kwargs["proxy_info"]
        self.assertEqual((proxy.proxy_host, proxy.proxy_port), ("127.0.0.1", 1080))
        self.assertEqual((proxy.proxy_user, proxy.proxy_pass), ("user@here", "proxy:/月@"))
        self.assertEqual(before, {key: os.environ.get(key) for key in keys})
        self.http.close.assert_called_once()
        detect.save_cache(self.root, result)
        cache = (self.root / detect.CACHE_FILENAME).read_text()
        for secret in ("private-access", "private-refresh", "proxy:/月@", token):
            self.assertNotIn(secret, cache)

    def test_never_accept_partial_or_ambiguous_results(self):
        first = _response(200, dict(nextPageToken="page2", quotaInfos=[self.limit]))
        for page, expected in (
                (_response(200, dict(quotaInfos=[dict(self.limit, quotaId="OtherPerUserPerMinute", details={"value": "9000"})])),
                 detect.NO_MATCH),
                (first, detect.INVALID_RESPONSE),
                (_response(429, {}), "429"),
                ((Mock(status=200), b"broken"), detect.INVALID_RESPONSE)):
            with self.subTest(expected=expected):
                result, reason = self.probe(first, page)
                self.assertIsNone(result)
                self.assertIn(expected, reason)

    def test_failure_classification_never_forwards_payloads(self):
        for code, error, expected in (
                (403, {"errors": [{"reason": "accessNotConfigured"}]}, "未启用"),
                (403, {"details": [{"reason": "SERVICE_DISABLED"}]}, "未启用"),
                (403, {"status": "SERVICE_DISABLED"}, "未启用"),
                (403, {"status": "PERMISSION_DENIED"}, "无权"),
                (404, {}, "404"), (429, {}, "429"), (503, {}, "暂时不可用")):
            with self.subTest(code=code, expected=expected):
                error["message"] = "private-access"
                result, reason = self.probe(_response(code, {"error": error}))
                self.assertIsNone(result)
                self.assertIn(expected, reason)
                self.assertNotIn("private-access", reason)
        result, reason = self.probe(TimeoutError("private-access"))
        self.assertIsNone(result)
        self.assertIn("网络", reason)
        self.assertNotIn("private-access", reason)
        self.assertEqual(self.probe(_response(200, {})), (None, detect.NO_MATCH))
        out_of_range = dict(self.limit, details={"value": "1"})
        result, reason = self.probe(_response(200, dict(quotaInfos=[out_of_range])))
        self.assertIsNone(result)
        self.assertIn("超出", reason)

    def test_invalid_refresh_does_not_launch_auth_or_remove_login(self):
        self.http.request.side_effect = [
            _response(400, dict(error="invalid_grant", error_description="private-refresh"))]
        with patch.object(gyb, "_run_oauth_flow") as browser, \
                patch.object(remember, "clear_login") as clear:
            result, reason = detect.detect_quota(self.settings, self.root)
        self.assertIsNone(result)
        self.assertIn("刷新", reason)
        self.assertNotIn("private-refresh", reason)
        browser.assert_not_called()
        clear.assert_not_called()
        self.http.close.assert_called_once()

    def test_no_request_without_matching_operator(self):
        for record in (None, dict(self.record, service_account=OTHER_SA),
                       dict(self.record, project="other-project")):
            self.login.return_value = record
            self.assertIsNone(self.probe()[0])
        self.login.reset_mock()
        self.settings.mode = logic.MODE_PERSONAL
        self.assertIsNone(self.probe()[0])
        self.settings.mode = logic.MODE_KEYLESS
        self.settings.impersonate_service_account = ""
        self.assertIsNone(self.probe()[0])
        self.login.assert_not_called()
        self.constructor.assert_not_called()

    def test_key_file_mode_uses_public_email_and_bound_operator_only(self):
        path = self.root / "account.json"
        path.write_text(json.dumps(dict(client_email=SA, project_id="not-the-project")))
        self.settings.mode = logic.MODE_SERVICE_ACCOUNT
        self.settings.service_account_path = str(path)
        self.settings.impersonate_service_account = OTHER_SA
        result, reason = self.probe(_response(200, dict(quotaInfos=[self.limit])))
        self.assertEqual(reason, "")
        self.assertEqual((result.service_account, result.project), (SA, PROJECT))

    def test_invalid_proxy_does_not_fall_back_to_direct_access(self):
        self.settings.proxy_type = "http"
        self.settings.proxy_host = ""
        result, reason = self.probe()
        self.assertIsNone(result)
        self.assertIn("代理", reason)
        self.constructor.assert_not_called()


class CacheAndSettingsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / detect.CACHE_FILENAME
        self.result = detect.QuotaDetection(SA, PROJECT, 6000, "id", 1000)

    def test_cache_expiry_and_binding(self):
        detect.save_cache(self.root, self.result)
        raw = json.loads(self.path.read_text())
        self.assertEqual(set(raw), {"service_account", "project", "value", "quota_id",
                                    "detected_at", "source"})
        self.assertEqual(raw["source"], "Cloud Quotas API")
        expiry = 1000 + 7 * 86400
        self.assertEqual(detect.load_cache(self.root, SA.upper(), now=expiry - 1), self.result)
        self.assertIsNone(detect.load_cache(self.root, SA, now=expiry))
        self.assertIsNone(detect.load_cache(self.root, SA, now=999))
        self.assertIsNone(detect.load_cache(self.root, OTHER_SA, now=1000))
        for changes in ({"project": "other"}, {"detected_at": "unknown"},
                        {"value": True}, {"value": 0}, {"source": "unknown"}):
            self.path.write_text(json.dumps(dict(raw, **changes)))
            self.assertIsNone(detect.load_cache(self.root, SA, now=1000))

    def test_missing_corrupt_and_interrupted_write(self):
        self.assertIsNone(detect.load_cache(self.root, SA))
        for content in ("[", "[]", "{}", "null"):
            self.path.write_text(content)
            self.assertIsNone(detect.load_cache(self.root, SA))
        detect.save_cache(self.root, self.result)
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            detect.save_cache(self.root, detect.QuotaDetection(SA, PROJECT, 15000, "id", 1500))
        self.assertEqual(list(self.root.iterdir()), [self.path])
        self.assertEqual(detect.load_cache(self.root, SA, now=2000), self.result)

    def test_profile_selects_core_and_gui_costs(self):
        for value, profile, cost in ((6000, "new", 60), (15000, "legacy", 5),
                                     (10200, "custom", 60)):
            with self.subTest(value=value):
                result = detect.QuotaDetection(SA, PROJECT, value, "id", 1000)
                self.assertEqual(result.profile, profile)
                self.assertEqual(logic.QUOTA_COST_PER_MESSAGE[result.profile], cost)
                self.assertEqual(gyb.quota_cost("gmail.users.messages.get", profile=result.profile),
                                 cost)

    def test_auto_detect_setting_tolerates_old_and_invalid_data(self):
        self.assertTrue(logic.GuiSettings.from_dict({}).auto_detect_quota)
        for invalid in ("false", 0, None, []):
            self.assertTrue(logic.GuiSettings.from_dict(
                {"auto_detect_quota": invalid}).auto_detect_quota)
        logic.save_settings(logic.GuiSettings(auto_detect_quota=False), self.root)
        self.assertFalse(logic.load_settings(self.root).auto_detect_quota)


class QuotaDetectionGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 GUI dependency not installed")
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import gyb_gui as gui

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        logic.save_settings(logic.GuiSettings(
            mode=logic.MODE_KEYLESS, impersonate_service_account=SA,
            quota_target_percent=72, adaptive_quota=False), self.root)
        project = remember.project_of(SA)
        login = dict(service_account=SA, project=project, refresh_token="mock-token")
        self.result = detect.QuotaDetection(
            service_account=SA, project=project, value=15000,
            quota_id="FooPerUserPerMinute", detected_at=time.time())
        for mock in (patch.object(remember, "supported", return_value=True),
                     patch.object(remember, "load_login", return_value=login)):
            mock.start()
            self.addCleanup(mock.stop)
        probe = patch.object(detect, "detect_quota", return_value=(self.result, ""))
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        with patch.object(logic, "app_config_dir", return_value=self.root), \
                patch.object(gui.MainWindow, "_stage_credentials"), \
                patch.object(gui.BatchController, "inspect"):
            self.window = gui.MainWindow()
        self.addCleanup(self.window.close)

    def wait_for_probe(self):
        deadline = time.monotonic() + 3
        while not self.window.quota_detect_button.isEnabled():
            self.app.processEvents()
            if time.monotonic() > deadline:
                self.fail("Quota detection did not complete")
            time.sleep(0.005)

    def test_settings_cache_preserves_manual_choice_until_forced(self):
        window = self.window
        self.assertTrue(window.auto_detect_quota_check.isChecked())
        self.probe.assert_not_called()
        window._goto_page(2)
        self.wait_for_probe()
        self.probe.assert_called_once()
        combo = window.quota_profile_combo
        self.assertEqual(combo.currentData(), logic.QUOTA_PROFILE_LEGACY)
        saved = logic.load_settings(self.root)
        self.assertEqual(saved.quota_profile, logic.QUOTA_PROFILE_LEGACY)
        self.assertEqual(saved.quota_target_percent, 72)
        self.assertFalse(saved.adaptive_quota)
        self.assertIn("15000", window.quota_detect_label.text().replace(",", ""))

        combo.setCurrentIndex(combo.findData(logic.QUOTA_PROFILE_NEW))
        window._save_settings()
        window._goto_page(0)
        window._goto_page(2)
        self.wait_for_probe()
        self.probe.assert_called_once()
        self.assertEqual(combo.currentData(), logic.QUOTA_PROFILE_NEW)

        window.quota_detect_button.click()
        self.wait_for_probe()
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(combo.currentData(), logic.QUOTA_PROFILE_LEGACY)

    def test_batch_quota_follows_detection_and_manual_settings(self):
        from PySide6.QtWidgets import QScrollArea
        import gyb_gui as gui

        window = self.window
        page = window.batch_page
        window.setStyleSheet(gui.QSS)
        window.resize(1024, 700)
        window.show()
        window._goto_page(5)
        self.probe.assert_not_called()
        self.assertIn("配置值 · 新项目", page.quota_summary.text())
        self.assertIn("自动探测开", page.quota_details.text())
        window._goto_page(2)
        self.wait_for_probe()
        self.assertIn("旧项目 · 每邮箱上限 15,000", page.quota_summary.text())
        self.assertIn("上次探测 15,000 单位/分钟（Cloud Quotas API）", page.quota_details.text())
        window.quota_profile_combo.setCurrentIndex(window.quota_profile_combo.findData("custom"))
        window.quota_units_spin.setValue(10000000)
        window.quota_target_spin.setValue(99)
        window.adaptive_quota_check.click()
        window.auto_detect_quota_check.click()
        window._goto_page(5)
        self.app.processEvents()
        self.assertIn("自定义上限 · 每邮箱上限 10,000,000", page.quota_summary.text())
        self.assertIn("目标利用率 99% · 自适应开", page.quota_summary.text())
        self.assertIn("自动探测关 · 手选配额 · 上次探测 15,000", page.quota_details.text())
        scroll = page.findChild(QScrollArea, "pageScroll")
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
        for label in (page.quota_summary, page.quota_details):
            self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()))
        window._goto_page(1)
        window.impersonate_edit.setText(OTHER_SA)
        window._goto_page(5)
        self.assertNotIn("15,000", page.quota_details.text())

    def test_probe_during_batch_does_not_change_submitted_limits(self):
        from gyb_batch import Batch

        window, page = self.window, self.window.batch_page
        window._goto_page(2)
        window._goto_page(5)
        page.set_busy(True)
        batch = Batch(self.root, ["one@example.org"])
        batch.resume()
        job, = batch.take(time.time())
        job.limit, job.remaining_units, job.target_percent = 6000, 125, 72
        page.set_batch(batch.to_dict())
        self.wait_for_probe()
        self.assertIn("新项目 · 每邮箱上限 6,000", page.quota_summary.text())
        self.assertIn("运行中 1 箱 · 合计剩余 125", page.quota_details.text())
        self.assertIn("下次启动时采用新配额", page.quota_details.text())
        self.assertIn("上次探测 15,000", page.quota_details.text())
        self.assertIn("剩余 125 / 6,000", page.model.index(0, 5).data())
        job.remaining_units = 0
        page.set_batch(batch.to_dict())
        self.assertIn("合计剩余 0 单位/分钟", page.quota_details.text())
        page.set_busy(False)
        self.assertIn("配置值 · 旧项目 · 每邮箱上限 15,000", page.quota_summary.text())
        self.assertNotIn("合计剩余", page.quota_details.text())

    def test_batch_page_reads_matching_cache_without_overwriting_configuration(self):
        detect.save_cache(self.root, self.result)
        self.window._goto_page(5)
        self.probe.assert_not_called()
        page = self.window.batch_page
        self.assertIn("配置值 · 新项目 · 每邮箱上限 6,000", page.quota_summary.text())
        self.assertIn("手选配额 · 上次探测 15,000", page.quota_details.text())

    def test_in_flight_result_preserves_manual_changes(self):
        import threading

        release = threading.Event()
        self.addCleanup(release.set)

        def delayed(*args, **kwargs):
            release.wait(3)
            return self.result, ""

        self.probe.side_effect = delayed
        window = self.window
        window._goto_page(2)
        self.assertFalse(window.quota_detect_button.isEnabled())
        combo = window.quota_profile_combo
        combo.setCurrentIndex(combo.findData(logic.QUOTA_PROFILE_CUSTOM))
        window.quota_units_spin.setValue(8000)
        release.set()
        self.wait_for_probe()
        self.probe.assert_called_once()
        self.assertEqual(combo.currentData(), logic.QUOTA_PROFILE_CUSTOM)
        self.assertEqual(window.quota_units_spin.value(), 8000)

    def test_force_while_off_fills_and_saves_custom_limit(self):
        window = self.window
        window.auto_detect_quota_check.click()
        window._goto_page(2)
        self.probe.assert_not_called()
        self.probe.return_value = (detect.QuotaDetection(SA, PROJECT, 8500, "id", time.time()), "")
        window.quota_detect_button.click()
        self.wait_for_probe()
        saved = logic.load_settings(self.root)
        self.assertFalse(saved.auto_detect_quota)
        self.assertEqual((saved.quota_profile, saved.quota_units_per_minute), ("custom", 8500))
        self.assertTrue(window.quota_units_spin.isEnabled())
        self.assertEqual(window.quota_units_spin.value(), 8500)
        self.assertIn("非标准值，按自定义处理", window.quota_detect_label.text())
        self.assertIn("Cloud Quotas API", window.quota_detect_label.text())
        self.assertEqual(window.progress.quota.cost_per_message, 60)

    def test_failed_manual_retry_preserves_choice_without_cache(self):
        window = self.window
        self.probe.return_value = (None, "Cloud Quotas API 未启用")
        window._goto_page(2)
        self.wait_for_probe()
        combo = window.quota_profile_combo
        combo.setCurrentIndex(combo.findData(logic.QUOTA_PROFILE_CUSTOM))
        window.quota_detect_button.click()
        self.wait_for_probe()
        self.assertIn("配额自动探测失败：Cloud Quotas API 未启用", window.log_view.toPlainText())
        self.assertIn("已沿用手动配额类型", window.log_view.toPlainText())
        window._goto_page(0)
        window._goto_page(2)
        self.wait_for_probe()
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(combo.currentData(), "custom")

    def test_switch_service_account_ignores_old_result(self):
        window = self.window
        window._goto_page(2)
        window._goto_page(1)
        window.impersonate_edit.setText(OTHER_SA)
        self.wait_for_probe()
        self.assertFalse((self.root / detect.CACHE_FILENAME).exists())
        window._goto_page(2)
        self.probe.assert_called_once()
        self.assertIn("不匹配", window.quota_detect_label.text())
        self.assertEqual(window.quota_profile_combo.currentData(), "new")

    def test_skip_when_not_logged_in_or_personal(self):
        window = self.window
        with patch.object(remember, "load_login", return_value=None):
            window._goto_page(2)
            self.assertIn("操作者登录", window.quota_detect_label.text())
        window._goto_page(1)
        window.mode_radios[logic.MODE_PERSONAL].click()
        window._goto_page(2)
        self.assertFalse(window.quota_detect_button.isEnabled())
        self.probe.assert_not_called()
