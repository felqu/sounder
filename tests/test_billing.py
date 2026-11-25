import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from billing import DAILY_MS, InputError, Store, month_later


class Tariffs(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "test.db")

    def begin(self, job_id, service="speech"):
        return self.store.begin(job_id, 1, service, False, 60)

    def test_free_limits_and_separate_pools(self):
        with self.assertRaises(InputError):
            self.begin("clone", "clone")
        with self.assertRaises(InputError):
            self.store.select(1, "voice", "ryan")
        for service in ("speech", "subtitles"):
            for i in range(2):
                job_id = f"{service}{i}"
                self.assertEqual(self.begin(job_id, service)["max_ms"], 30000)
                self.store.finish(job_id, 30000)
            with self.assertRaises(InputError):
                self.begin(f"{service}3", service)
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET day='2000-01-01'")
        self.assertEqual(self.begin("next_day")["max_ms"], 30000)

    def test_declined_and_duplicate_requests(self):
        self.begin("failed")
        with self.assertRaises(ValueError):
            self.store.finish("failed", 30001)
        self.store.transition("failed", "staging", "failed")
        self.assertIsNone(self.begin("failed"))
        self.begin("ok")
        self.store.finish("ok", 1)
        self.assertEqual(self.store.profile(1)[1], 0)
        self.assertIsNotNone(self.begin("second"))

    def test_credit_rounding_and_idempotency(self):
        for _ in range(2):
            self.store.purchase(1, "buy:1", "credits")
        for service, duration, cost in (("speech", 90000, 10), ("subtitles", 90001, 20), ("clone", 60001, 20)):
            before = self.store.profile(1)[1]
            self.begin(service, service)
            self.store.finish(service, duration)
            self.store.finish(service, duration)
            self.assertEqual(self.store.profile(1)[1], before-cost)
        self.assertEqual(self.store.profile(1)[1], 50)

    def test_subscription_limits(self):
        self.store.purchase(1, "month", "month")
        for service, limit in DAILY_MS.items():
            self.assertEqual(self.begin(service, service)["max_ms"], limit)
            self.store.finish(service, limit-1)
            job = self.begin(f"last-{service}", service)
            self.assertEqual(job["max_ms"], 1)
            self.store.finish(job["id"], 1)
            with self.assertRaises(InputError):
                self.begin(f"extra-{service}", service)
        with self.store.transaction() as db:
            db.execute("UPDATE accounts SET until_ts=0")
        with self.assertRaises(InputError):
            self.begin("expired")
        self.assertEqual(month_later(datetime(2024, 1, 31, tzinfo=UTC)).day, 29)

    def test_promos_and_discount_consumption(self):
        self.store.add_promo("gift", "credits", 20)
        self.store.add_promo("sale", "discount", 15)
        self.store.add_promo("week", "days", 7)
        self.store.redeem(1, "Gift")
        with self.assertRaises(InputError):
            self.store.redeem(1, "GIFT")
        self.store.redeem(2, "GIFT")
        self.store.redeem(1, "WEEK")
        until = self.store.profile(1)[0]["until_ts"]
        self.store.redeem(1, "SALE")
        self.assertEqual(self.store.purchase(1, "month", "month"), 255)
        self.assertEqual(self.store.purchase(1, "month", "month"), 255)
        self.assertGreater(self.store.profile(1)[0]["until_ts"], until)
        self.assertEqual(self.store.purchase(1, "pack", "credits"), 100)
        self.assertEqual(self.store.profile(1)[1], 120)

    def test_simultaneous_jobs_for_one_account(self):
        def accept(i):
            try:
                return bool(self.begin(str(i)))
            except InputError:
                return False
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(accept, range(4))), 1)
