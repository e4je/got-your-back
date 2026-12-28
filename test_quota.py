"""Headless tests for core quota limiting / retry classification."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import gyb


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class FakeRequest:
    def __init__(self, method_id, uri=""):
        self.methodId = method_id
        self.uri = uri


class CostTests(unittest.TestCase):
    def test_new_profile_costs(self):
        self.assertEqual(gyb.quota_cost("gmail.users.messages.get"), 60)
        self.assertEqual(gyb.quota_cost("gmail.users.messages.list"), 5)
        self.assertEqual(
            gyb.quota_cost("gmail.users.messages.attachments.get"), 20)
        self.assertEqual(gyb.quota_cost("gmail.users.labels.list"), 1)
        self.assertEqual(gyb.quota_cost("gmail.users.getProfile"), 1)

    def test_metadata_get_cheaper(self):
        req = FakeRequest("gmail.users.messages.get",
                          "https://gmail.googleapis.com/x?format=minimal")
        self.assertEqual(
            gyb.quota_cost("gmail.users.messages.get", req), 20)
        raw = FakeRequest("gmail.users.messages.get",
                          "https://gmail.googleapis.com/x?format=raw")
        self.assertEqual(
            gyb.quota_cost("gmail.users.messages.get", raw), 60)

    def test_legacy_profile_costs(self):
        self.assertEqual(
            gyb.quota_cost("gmail.users.messages.get", profile="legacy"), 5)
        self.assertEqual(
            gyb.QUOTA_PROFILES["legacy"]["units_per_minute"], 15000)
        self.assertEqual(
            gyb.QUOTA_PROFILES["new"]["units_per_minute"], 6000)

    def test_unknown_method_not_tracked(self):
        self.assertIsNone(gyb.quota_cost("drive.about.get"))


class LimiterTests(unittest.TestCase):
    def make(self, **kwargs):
        clock = FakeClock()
        emitted = []
        limiter = gyb.QuotaLimiter(clock=clock.time, sleep=clock.sleep,
                                   emit=emitted.append, **kwargs)
        return limiter, clock, emitted

    def test_target_limit_and_snapshot(self):
        limiter, clock, _ = self.make(profile="new", target_percent=80)
        self.assertEqual(limiter.limit, 6000)
        self.assertEqual(limiter.target_limit, 4800)
        limiter.acquire(4320, calls=72)
        snap = limiter.snapshot()
        self.assertEqual(snap["used_window"], 4320)
        self.assertEqual(snap["percent"], 72.0)
        self.assertEqual(snap["remaining_units"], 1680)
        self.assertEqual(snap["remaining_messages"], 28)
        self.assertEqual(snap["total_units"], 4320)
        self.assertEqual(snap["total_calls"], 72)

    def test_proactive_wait_until_window_expires(self):
        limiter, clock, emitted = self.make(profile="new",
                                            target_percent=80)
        limiter.acquire(4800)          # fills target budget at t=1000
        waited = limiter.acquire(60)   # must wait for window to slide
        self.assertGreaterEqual(waited, 59)
        self.assertTrue(any(e["state"] == "waiting" for e in emitted))
        self.assertEqual(limiter.used_window(), 60)

    def test_no_wait_under_target(self):
        limiter, clock, _ = self.make(profile="legacy",
                                      target_percent=80)
        self.assertEqual(limiter.acquire(100), 0.0)
        self.assertEqual(clock.slept, [])

    def test_oversized_cost_does_not_deadlock(self):
        limiter, clock, _ = self.make(profile="custom",
                                      units_per_minute=100,
                                      target_percent=80)
        with self.assertRaises(ValueError):
            limiter.acquire(500)
        self.assertEqual(limiter.total_units, 0)

    def test_custom_units(self):
        limiter, _, _ = self.make(profile="custom",
                                  units_per_minute=12000,
                                  target_percent=50)
        self.assertEqual((limiter.limit, limiter.target_limit),
                         (12000, 6000))


class RetryTests(unittest.TestCase):
    def test_decisions(self):
        self.assertEqual(
            gyb.retry_decision(403, "userRateLimitExceeded"), "retry")
        self.assertEqual(
            gyb.retry_decision(403, "rateLimitExceeded"), "retry")
        self.assertEqual(gyb.retry_decision(429, "whatever"), "retry")
        self.assertEqual(gyb.retry_decision(503, "backendError"), "retry")
        self.assertEqual(gyb.retry_decision(500, "internalError"), "retry")
        self.assertEqual(
            gyb.retry_decision(403, "dailyLimitExceeded"), "daily_limit")
        self.assertEqual(gyb.retry_decision(404, "notFound"), "fatal")
        self.assertEqual(
            gyb.retry_decision(403, "insufficientPermissions"), "fatal")

    def test_backoff_capped_with_jitter(self):
        self.assertAlmostEqual(
            gyb.backoff_seconds(1, rand=lambda: 0.5), 2.5)
        self.assertAlmostEqual(
            gyb.backoff_seconds(20, rand=lambda: 0.5), 60.5)

    def test_backoff_emits_countdown(self):
        slept, emitted = [], []
        waited = gyb._backoff(3, 10, "userRateLimitExceeded",
                              sleep=slept.append, emit=emitted.append)
        self.assertGreater(waited, 8)
        self.assertAlmostEqual(sum(slept), waited, places=5)
        self.assertTrue(emitted)
        self.assertEqual(emitted[0]["state"], "rate_limited")
        self.assertGreater(emitted[0]["wait_seconds"],
                           emitted[-1]["wait_seconds"])

    def test_cli_quota_args(self):
        args = gyb.SetupOptionParser(["--email", "a@b.com"])
        self.assertEqual(
            (args.quota_profile, args.quota_target_percent), ("new", 80))
        args = gyb.SetupOptionParser(
            ["--email", "a@b.com", "--quota-profile", "legacy",
             "--quota-target-percent", "90"])
        self.assertEqual(
            (args.quota_profile, args.quota_target_percent), ("legacy", 90))
        with self.assertRaises(SystemExit):
            gyb.SetupOptionParser(
                ["--email", "a@b.com", "--quota-profile", "custom"])


class QuotaPersistenceTests(unittest.TestCase):
    def test_window_survives_new_process_and_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = gyb.quota_window_path(tmp, "He@Riniba.top")
            self.assertEqual(path, gyb.quota_window_path(tmp, " he@riniba.top "))
            self.assertNotEqual(path, gyb.quota_window_path(tmp, "other@example.org"))
            wall = [100000.0]
            first = gyb.QuotaLimiter(emit=lambda s: None, persist_path=path,
                                     mailbox="he@riniba.top",
                                     wall_clock=lambda: wall[0])
            first.acquire(600)
            wall[0] += 30
            second = gyb.QuotaLimiter(emit=lambda s: None, persist_path=path,
                                      mailbox="he@riniba.top",
                                      wall_clock=lambda: wall[0])
            self.assertEqual(second.used_window(), 600)
            self.assertEqual(second.snapshot()["remaining_units"], 5400)
            wall[0] += 31
            third = gyb.QuotaLimiter(emit=lambda s: None, persist_path=path,
                                     mailbox="he@riniba.top",
                                     wall_clock=lambda: wall[0])
            self.assertEqual(third.used_window(), 0)

    def test_corrupt_window_file_degrades_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = gyb.quota_window_path(tmp, "a@example.org")
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as handle:
                handle.write("not json")
            limiter = gyb.QuotaLimiter(emit=lambda s: None, persist_path=path,
                                       mailbox="a@example.org")
            self.assertEqual(limiter.used_window(), 0)
            limiter.acquire(60)
            self.assertEqual(limiter.used_window(), 60)

    def test_immediate_restart_includes_batch_sent_after_small_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            path = gyb.quota_window_path(tmp, "a@example.org")
            args = dict(clock=clock.time, sleep=clock.sleep, wall_clock=clock.time,
                        persist_path=path, mailbox="a@example.org", emit=lambda s: None)
            first = gyb.QuotaLimiter(**args)
            first.acquire(5)
            first.acquire(600)
            self.assertLess(sum(clock.slept), 1)
            # A killed worker may never get a chance to flush on exit.
            second = gyb.QuotaLimiter(**args)
            self.assertEqual(second.used_window(), 605)
            self.assertEqual(second.total_units, 0)
            self.assertNotIn("a@example.org", Path(path).read_text(encoding="utf-8"))
            clock.now = 1060
            self.assertEqual(second.used_window(), 600)

    def test_lower_target_on_restart_cannot_wait_beyond_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            args = dict(clock=clock.time, sleep=clock.sleep, wall_clock=clock.time,
                        persist_path=gyb.quota_window_path(tmp, "a@example.org"),
                        emit=lambda s: None)
            gyb.QuotaLimiter(**args).acquire(4800)
            clock.now += 20
            second = gyb.QuotaLimiter("custom", 100, 60, **args)
            self.assertAlmostEqual(second.acquire(60), 40)
            self.assertEqual(second.used_window(), 60)

    def test_invalid_numeric_values_do_not_break_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            path = Path(gyb.quota_window_path(tmp, "a@example.org"))
            path.parent.mkdir()
            entries = [[999, 10**400], [999, True], [999, -2], [990, 5]]
            path.write_text(json.dumps({"entries": entries}), encoding="utf-8")
            limiter = gyb.QuotaLimiter(persist_path=path, clock=clock.time,
                                       wall_clock=clock.time, emit=lambda s: None)
            self.assertEqual(limiter.snapshot()["used_window"], 5)

    def test_old_window_only_applies_to_matching_mailbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(gyb.quota_window_path(tmp, "a@example.org"))
            path.parent.mkdir()
            data = {"mailbox": "A@example.org", "entries": [[999, 5], [940, 60], [980, 1]]}
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(gyb._load_quota_window(path, 1000, "a@example.org"),
                             [(980, 1), (999, 5)])
            self.assertEqual(gyb._load_quota_window(path, 1000, "b@example.org"), [])

    def test_failed_replace_preserves_window_and_removes_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            path = Path(gyb.quota_window_path(tmp, "a@example.org"))
            limiter = gyb.QuotaLimiter(persist_path=path, clock=clock.time,
                                       wall_clock=clock.time, emit=lambda s: None)
            limiter.acquire(5)
            previous = path.read_bytes()
            clock.now += 2
            with patch.object(gyb.os, "replace", side_effect=PermissionError):
                limiter.acquire(60)
            self.assertEqual(limiter.used_window(), 65)
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_short_count_reports_final_charge_and_keeps_mailboxes_separate(self):
        service = Mock()
        request = service.users().messages().list.return_value
        request.methodId = "gmail.users.messages.list"
        request.execute.return_value = {"messages": []}
        events = []
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
             patch.multiple(gyb, create=True, options=None, gmail=None, _quota_limiter=None), \
             patch.object(gyb, "doGYBCheckForUpdates"), \
             patch.object(gyb, "buildGAPIServiceObject", return_value=service), \
             patch.object(gyb, "emit_status", events.append):
            for email, used in (("a@example.org", 5), ("b@example.org", 5), ("A@example.org", 10)):
                events.clear()
                gyb.main(["--email", email, "--action", "count", "--service-account",
                          "--config-folder", tmp])
                self.assertEqual(events[0]["used_window"], used - 5)
                self.assertEqual(events[-1]["used_window"], used)
                self.assertEqual(events[-1]["total_calls"], 1)

    def test_count_cannot_replace_window_during_same_mailbox_backup(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.multiple(gyb, create=True, options=None, _quota_limiter=None), \
             patch.object(gyb, "run_action") as run, \
             gyb.export_lock("mail:locked@example.org"):
            with self.assertRaisesRegex(SystemExit, "already in use"):
                gyb.main(["--action", "count", "--email", "Locked@Example.org",
                          "--config-folder", tmp])
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
