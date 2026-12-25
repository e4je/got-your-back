"""Headless tests for core quota limiting / retry classification."""

import unittest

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
        limiter.acquire(500)  # larger than whole budget: allowed once
        self.assertEqual(limiter.total_units, 500)

    def test_custom_units(self):
        limiter, _, _ = self.make(profile="custom",
                                  units_per_minute=12000,
                                  target_percent=50)
        self.assertEqual((limiter.limit, limiter.target_limit),
                         (12000, 6000))


class BatchFailureTests(unittest.TestCase):
    def test_missing_callbacks_recorded(self):
        class FakeBatch:
            _order = ["a", "b", "c"]
        gyb.batch_failures.clear()
        gyb.batch_succeeded.clear()
        gyb.batch_succeeded.add("a")
        gyb.batch_failures.append(
            {"kind": "backup", "id": "b", "error": "403"})
        gyb.collect_batch_failures(FakeBatch(), "backup")
        self.assertEqual(
            sorted(f["id"] for f in gyb.batch_failures), ["b", "c"])
        gyb.batch_failures.clear()
        gyb.batch_succeeded.clear()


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


if __name__ == "__main__":
    unittest.main()
