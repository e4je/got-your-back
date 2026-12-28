"""Offline quota feedback tests with a shared monotonic clock for retries."""

import io
import sqlite3
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from googleapiclient.errors import HttpError
from googleapiclient.http import BatchHttpRequest, HttpRequest

import gyb
from test_download import http_error
from test_quota import FakeClock, FakeRequest


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        self.log = ctx.enter_context(redirect_stdout(io.StringIO()))
        ctx.enter_context(redirect_stderr(self.log))
        self.clock = FakeClock()
        self.events = []
        self.limiter = gyb.QuotaLimiter("custom", 300, 80, self.clock.time,
                                        self.clock.sleep, self.events.append)
        opts = gyb.SetupOptionParser(["--batch-size", "10"])
        ctx.enter_context(patch.multiple(gyb, create=True, options=opts,
                                         _quota_limiter=self.limiter))
        ctx.enter_context(patch.object(gyb.time, "sleep", self.clock.sleep))

    def successful_window(self, limiter):
        for _ in range(3):
            limiter.record_result(True)
            self.clock.now += 30

    def test_streak_cap_recovery_and_isolation(self):
        other = gyb.QuotaLimiter(clock=self.clock.time)
        for _ in range(11):
            self.successful_window(self.limiter)
        self.assertEqual(self.limiter.target_percent, 100)
        self.limiter.record_result(False, rate_limited=True)
        self.assertTrue(self.events[-1]["adaptive"])
        self.assertEqual(self.events[-1]["target_percent"], 75)
        self.assertEqual(self.events[-1]["target_limit"], 225)
        self.assertEqual(other.target_percent, 80)
        self.limiter.record_result(True)
        self.clock.now += 60
        self.limiter.record_result(False)
        self.limiter.record_result(True)
        self.limiter.record_result(True)
        self.assertEqual(self.limiter.target_percent, 75)
        self.successful_window(self.limiter)
        self.assertEqual(self.limiter.target_percent, 77)
        for _ in range(10):
            self.limiter.record_result(False, rate_limited=True)
        self.assertEqual(self.limiter.target_percent, 40)
        self.assertEqual(self.clock.slept, [])

    def test_cli_fixed_and_single_request_floor(self):
        for action, units, expected in (("backup", 75, 60), ("count", 7, 5)):
            gyb.options = gyb.SetupOptionParser([
                "--action", action, "--quota-profile", "custom",
                "--quota-units-per-minute", str(units)])
            gyb._quota_limiter = None
            limiter = gyb.get_quota_limiter()
            self.assertTrue(limiter.adaptive)
            limiter.record_result(False, rate_limited=True)
            self.assertEqual(limiter.target_limit, expected)
        gyb.options = gyb.SetupOptionParser(["--no-adaptive-quota"])
        gyb._quota_limiter = None
        fixed = gyb.get_quota_limiter()
        self.assertFalse(fixed.snapshot()["adaptive"])
        fixed.record_result(False, rate_limited=True)
        self.successful_window(fixed)
        self.assertEqual(fixed.target_percent, 80)

    def test_small_restore_target_is_a_cli_error(self):
        gyb.options = gyb.SetupOptionParser([
            "--action", "restore", "--quota-profile", "custom",
            "--quota-units-per-minute", "10"])
        gyb._quota_limiter = None
        with self.assertRaises(SystemExit) as stop:
            gyb.getQuota(FakeRequest("gmail.users.messages.insert"))
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("配额目标", self.log.getvalue())

    def test_single_request_throttle_uses_one_retry_delay(self):
        request = FakeRequest("gmail.users.messages.list")
        request.execute = Mock(side_effect=[http_error(403, "userRateLimitExceeded", 7),
                                            http_error(503, "backendError", 7), {}])
        self.assertEqual(gyb.callGAPI(request, None), {})
        self.assertEqual(self.limiter.target_percent, 60)
        self.assertEqual(self.clock.time(), 1014)
        self.assertEqual(self.limiter.total_units, 15)

    def test_history_404_propagates_by_status_and_costs_two(self):
        request = FakeRequest("gmail.users.history.list")
        request.execute = Mock(side_effect=http_error(404, "unrecognized"))
        with self.assertRaises(HttpError):
            gyb.callGAPI(request, None, throw_statuses=(404,))
        self.assertEqual(self.limiter.total_units, 2)
        self.assertEqual(self.limiter.target_percent, 80)

    def throttled_download(self, whole_batch=False, probe=False):
        sent = []

        def new_batch():
            batch = BatchHttpRequest(batch_uri="https://example.invalid/batch")

            def execute():
                sent.append((self.clock.time(), "".join(batch._order)))
                if len(sent) == 1 and whole_batch:
                    raise http_error(429, "unknown", 75)
                for uid in batch._order:
                    if len(sent) == 1:
                        batch._callbacks[uid](uid, None, http_error(429, "unknown", 75))
                    else:
                        batch._callbacks[uid](uid, {"id": uid, "sizeEstimate": 1}, None)
            batch.execute = execute
            return batch

        client = Mock()
        client.new_batch_http_request.side_effect = new_batch
        client.users().messages().get.side_effect = lambda **kw: HttpRequest(
            None, None, "https://example.invalid/?format=" + kw["format"],
            methodId="gmail.users.messages.get")
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        gyb.options.memory_limit = int(probe)
        failed = set()
        with patch.multiple(gyb, create=True, gmail=client, sqlconn=conn), \
                patch.object(gyb, "backup_message", return_value=1) as saved, \
                patch.object(gyb, "_backoff", wraps=gyb._backoff) as backoff:
            gyb.download_messages(list("abcd"), "backup", failed)
        self.assertFalse(failed)
        self.assertEqual([c.args[0]["id"] for c in saved.call_args_list], list("abcd"))
        self.assertEqual(backoff.call_count, 1)
        self.assertEqual(sent[1][0], 1075)
        self.assertEqual([ids for _, ids in sent],
                         ["abcd"] + (["abcd"] if probe else []) + ["abc", "d"])
        self.assertEqual(self.events[1]["target_percent"], 60)

    def test_throttled_batch_envelope_splits_on_retry(self):
        self.throttled_download(whole_batch=True)

    def test_multiple_throttled_callbacks_reduce_once(self):
        self.throttled_download()

    def test_throttled_size_probe_splits_raw_download(self):
        self.throttled_download(probe=True)
