"""Transactional accounting and job metadata for one Telegram polling bot."""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from voice import PROJECT, VOICES

DEFAULT_DB = PROJECT / "data" / "bot.sqlite3"


class InputError(ValueError):
    """Safe to show in chat."""


@dataclass(frozen=True)
class ServiceLimit:
    per_day: int
    seconds: int


def integer_setting(name, default, minimum):
    try:
        value = int(os.getenv(name, default))
        if value >= minimum:
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} должен быть целым числом от {minimum}.")


class Store:
    def __init__(self, path):
        self.limits = {}
        for service, per_day in (("speech", 2), ("subtitles", 2), ("clone", 0)):
            prefix = f"BOT_FREE_{service.upper()}"
            self.limits[service] = ServiceLimit(
                integer_setting(f"{prefix}_PER_DAY", per_day, 0),
                integer_setting(f"{prefix}_SECONDS", 30, 1),
            )
        voices = os.getenv("BOT_FREE_VOICES", "vivian,serena,uncle_fu")
        self.voices = tuple(dict.fromkeys(v.strip().lower() for v in voices.split(",")))
        if not all(v in VOICES for v in self.voices):
            raise ValueError("BOT_FREE_VOICES должен содержать голоса из списка " + ", ".join(VOICES))
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    uid INTEGER PRIMARY KEY, voice TEXT, clone_mode INTEGER DEFAULT 0, sample TEXT
                );
                CREATE TABLE IF NOT EXISTS dialogs (
                    uid INTEGER PRIMARY KEY, screen TEXT NOT NULL, revision TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS channel_rules (
                    effective_at INTEGER PRIMARY KEY, on_start INTEGER NOT NULL, channels TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, uid INTEGER, service TEXT, plan TEXT, day TEXT,
                    max_ms INTEGER, voice TEXT, deadline INTEGER, remote INTEGER, state TEXT,
                    used_ms INTEGER DEFAULT 0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active ON jobs(uid)
                    WHERE state NOT IN ('done','failed');
                CREATE INDEX IF NOT EXISTS daily_usage ON jobs(uid, day, service, plan, state);
            """)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def account(self, db, uid):
        db.execute("INSERT OR IGNORE INTO accounts(uid, voice) VALUES (?,?)", (uid, self.voices[0]))
        account = dict(db.execute("SELECT voice, clone_mode, sample FROM accounts WHERE uid=?", (uid,)).fetchone())
        if account["voice"] not in self.voices:
            account["voice"] = self.voices[0]
        if not self.limits["clone"].per_day:
            account.update(clone_mode=False, sample=None)
        return account

    def profile(self, uid):
        with self.transaction() as db:
            return self.account(db, uid)

    def remaining(self, db, uid, day):
        used = dict(db.execute("""SELECT service, count(*) FROM jobs
                                  WHERE uid=? AND day=? AND plan='free' AND state='done'
                                  GROUP BY service""", (uid, day)))
        return {service: max(0, limit.per_day - used.get(service, 0))
                for service, limit in self.limits.items()}

    def remaining_today(self, uid):
        with self.transaction() as db:
            return self.remaining(db, uid, datetime.now(UTC).date().isoformat())

    def publish_channels(self, effective_at, on_start, channels):
        with self.transaction() as db:
            now = int(time.time())
            if effective_at is not None and effective_at <= now:
                raise InputError("Для отложенной публикации укажите будущее время.")
            # Keep the currently effective rule and replace any pending publication.
            db.execute("""DELETE FROM channel_rules WHERE effective_at > ? OR effective_at <
                       (SELECT max(effective_at) FROM channel_rules WHERE effective_at <= ?)""", (now, now))
            db.execute("INSERT OR REPLACE INTO channel_rules VALUES (?,?,?)",
                       (effective_at if effective_at is not None else now, on_start, json.dumps(channels)))

    def cancel_channel_publication(self):
        with self.transaction() as db:
            return db.execute("DELETE FROM channel_rules WHERE effective_at > ?", (int(time.time()),)).rowcount

    def channel_rules(self):
        with self.transaction() as db:
            now = int(time.time())
            rows = db.execute("""SELECT * FROM channel_rules WHERE effective_at >=
                              coalesce((SELECT max(effective_at) FROM channel_rules WHERE effective_at <= ?), 0)
                              ORDER BY effective_at""", (now,))
            return [(r["effective_at"], bool(r["on_start"]), json.loads(r["channels"])) for r in rows]

    def required_channels(self, uid, *, at_start=False):
        with self.transaction() as db:
            now = int(time.time())
            rule = db.execute("""SELECT * FROM channel_rules WHERE effective_at <= ?
                                 ORDER BY effective_at DESC LIMIT 1""", (now,)).fetchone()
            if not rule or (at_start and not rule["on_start"]):
                return []
            return json.loads(rule["channels"])

    def dialog(self, uid):
        with self.transaction() as db:
            row = db.execute("SELECT screen, revision FROM dialogs WHERE uid=?", (uid,)).fetchone()
            return tuple(row) if row else ("home", "")

    def set_dialog(self, uid, screen, revision):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO dialogs VALUES (?,?,?)", (uid, screen, revision))

    def mode(self, uid, clone=False, sample=None):
        if clone and not self.limits["clone"].per_day:
            raise InputError("Клонирование сейчас недоступно.")
        with self.transaction() as db:
            self.account(db, uid)
            db.execute("UPDATE accounts SET clone_mode=?, sample=? WHERE uid=?", (clone, sample, uid))

    def use_standard_voice(self, uid):
        with self.transaction() as db:
            db.execute("UPDATE accounts SET clone_mode=0 WHERE uid=? AND clone_mode=1", (uid,))

    def select_voice(self, uid, voice):
        if voice not in self.voices:
            raise InputError("Доступные голоса для /voice — " + ", ".join(self.voices))
        with self.transaction() as db:
            self.account(db, uid)
            db.execute("UPDATE accounts SET voice=?, clone_mode=0 WHERE uid=?", (voice, uid))

    def begin(self, job_id, uid, service, remote, timeout):
        now = datetime.now(UTC)
        day = now.date().isoformat()
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
                return None
            account = self.account(db, uid)
            if db.execute("SELECT 1 FROM jobs WHERE uid=? AND state NOT IN ('done','failed')", (uid,)).fetchone():
                raise InputError("Предыдущий запрос ещё обрабатывается.")
            limit = self.limits[service]
            if not limit.per_day:
                raise InputError("Эта услуга сейчас недоступна. Доступные услуги — /limits.")
            if not self.remaining(db, uid, day)[service]:
                raise InputError("Дневной лимит этой услуги исчерпан. Новый лимит будет доступен в 00:00 UTC.")
            db.execute("""INSERT INTO jobs(id,uid,service,plan,day,max_ms,voice,deadline,remote,state)
                          VALUES (?,?,?,'free',?,?,?,?,?,'staging')""",
                       (job_id, uid, service, day, limit.seconds * 1000, account["voice"], int(now.timestamp())+timeout, remote))
            return dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def finish(self, job_id, duration_ms):
        with self.transaction() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job["state"] in {"done", "failed"}:
                return
            if not 0 < duration_ms <= job["max_ms"]:
                raise ValueError("Result exceeds the authorized duration")
            db.execute("UPDATE jobs SET state='done', used_ms=? WHERE id=?", (duration_ms, job_id))

    def transition(self, job_id, state, new_state):
        with self.transaction() as db:
            changed = db.execute("UPDATE jobs SET state=? WHERE id=? AND state=?", (new_state, job_id, state))
            return changed.rowcount == 1

    def pending(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM jobs WHERE state NOT IN ('done','failed')")]

    def lookup(self, job_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return dict(row) if row else None
