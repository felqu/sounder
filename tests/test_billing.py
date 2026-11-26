import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from billing import InputError, Store


class FreeQuotas(unittest.TestCase):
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
            self.store.select_voice(1, "ryan")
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
        self.store.finish("ok", 1)
        self.assertEqual(self.store.remaining_today(1)["speech"], 1)
        self.assertIsNotNone(self.begin("second"))

    def test_edited_limits_apply_to_existing_users_on_restart(self):
        self.begin("first")
        self.store.finish("first", 2000)
        with patch.dict(os.environ, BOT_FREE_SPEECH_PER_DAY="1", BOT_FREE_SUBTITLES_SECONDS="45",
                        BOT_FREE_CLONE_PER_DAY="1", BOT_FREE_CLONE_SECONDS="10", BOT_FREE_VOICES="ryan"):
            self.store = Store(self.store.path)
        self.assertEqual(self.store.remaining_today(1), {"speech": 0, "subtitles": 2, "clone": 1})
        with self.assertRaises(InputError):
            self.begin("second")
        clone = self.begin("clone", "clone")
        self.assertEqual((clone["voice"], clone["max_ms"]), ("ryan", 10000))
        self.store.finish("clone", 10000)
        with self.assertRaises(InputError):
            self.begin("another", "clone")
        self.assertEqual(self.begin("video", "subtitles")["max_ms"], 45000)

    def test_legacy_subscription_cannot_increase_limits_or_bypass_channels(self):
        path = self.store.path.with_name("legacy.db")
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE accounts(uid INTEGER PRIMARY KEY, plan TEXT, until_ts INTEGER, discount INTEGER,
                                      voice TEXT, clone_mode INTEGER, sample TEXT);
                INSERT INTO accounts VALUES (1,'subscription',9999999999,25,'ryan',1,'file-id');
                CREATE TABLE purchases(operation TEXT PRIMARY KEY, uid INTEGER, product TEXT, price INTEGER, discount INTEGER);
                INSERT INTO purchases VALUES ('old',1,'month',300,0);
            """)
        self.store = Store(path)
        self.assertEqual(self.store.profile(1), {"voice": "vivian", "clone_mode": False, "sample": None})
        self.store.publish_channels(None, False, [{"id": -1001}])
        self.assertEqual(self.store.required_channels(1), [{"id": -1001}])
        with self.assertRaises(InputError):
            self.begin("clone", "clone")
        for job_id in ("one", "two"):
            job = self.begin(job_id)
            self.assertEqual((job["plan"], job["voice"], job["max_ms"]), ("free", "vivian", 30000))
            self.store.finish(job_id, 1000)
        with self.assertRaises(InputError):
            self.begin("three")

    def test_invalid_configuration(self):
        for name, value in [("BOT_FREE_VOICES", ""), ("BOT_FREE_VOICES", "unknown"),
                            ("BOT_FREE_SPEECH_PER_DAY", "-1"), ("BOT_FREE_SUBTITLES_SECONDS", "0"),
                            ("BOT_FREE_CLONE_PER_DAY", "oops")]:
            with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                with self.assertRaisesRegex(ValueError, name):
                    Store(self.store.path)

    def test_simultaneous_jobs_for_one_account(self):
        def accept(i):
            try:
                return bool(self.begin(str(i)))
            except InputError:
                return False
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(accept, range(4))), 1)
