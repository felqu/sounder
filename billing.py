"""Transactional accounting and job metadata for one Telegram polling bot."""

import argparse
import calendar
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from voice import DEFAULT_VOICE, PROJECT, VOICES

FREE_VOICES = VOICES[:3]
BLOCK_MS = {"speech": 90_000, "subtitles": 90_000, "clone": 60_000}
DAILY_MS = {"speech": 600_000, "subtitles": 600_000, "clone": 300_000}
PRODUCT_PRICES = {"credits": 100, "month": 300}
DEFAULT_DB = PROJECT / "data" / "bot.sqlite3"


class InputError(ValueError):
    """Safe to show in chat."""


def month_later(start):
    year, month = start.year + start.month // 12, start.month % 12 + 1
    return start.replace(year=year, month=month, day=min(start.day, calendar.monthrange(year, month)[1]))


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    uid INTEGER PRIMARY KEY, plan TEXT DEFAULT 'free', until_ts INTEGER DEFAULT 0,
                    discount INTEGER DEFAULT 0, voice TEXT DEFAULT 'vivian', clone_mode INTEGER DEFAULT 0,
                    sample TEXT
                );
                CREATE TABLE IF NOT EXISTS dialogs (
                    uid INTEGER PRIMARY KEY, screen TEXT NOT NULL, revision TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ledger (
                    operation TEXT PRIMARY KEY, uid INTEGER NOT NULL, credits INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ledger_user ON ledger(uid);
                CREATE TABLE IF NOT EXISTS promos (code TEXT PRIMARY KEY, kind TEXT, amount INTEGER);
                CREATE TABLE IF NOT EXISTS redemptions (
                    uid INTEGER, code TEXT, PRIMARY KEY(uid,code)
                );
                CREATE TABLE IF NOT EXISTS purchases (
                    operation TEXT PRIMARY KEY, uid INTEGER, product TEXT, price INTEGER, discount INTEGER
                );
                CREATE INDEX IF NOT EXISTS purchases_user ON purchases(uid);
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

    @staticmethod
    def account(db, uid):
        db.execute("INSERT OR IGNORE INTO accounts(uid) VALUES (?)", (uid,))
        return db.execute("SELECT * FROM accounts WHERE uid=?", (uid,)).fetchone()

    @staticmethod
    def balance(db, uid):
        return db.execute("SELECT coalesce(sum(credits),0) FROM ledger WHERE uid=?", (uid,)).fetchone()[0]

    def profile(self, uid):
        with self.transaction() as db:
            return dict(self.account(db, uid)), self.balance(db, uid)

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
            exempt = db.execute("""SELECT EXISTS(SELECT 1 FROM purchases WHERE uid=?) OR
                                   EXISTS(SELECT 1 FROM accounts WHERE uid=? AND until_ts>?)""",
                                (uid, uid, now)).fetchone()[0]
            return [] if exempt else json.loads(rule["channels"])

    def dialog(self, uid):
        with self.transaction() as db:
            row = db.execute("SELECT screen, revision FROM dialogs WHERE uid=?", (uid,)).fetchone()
            return tuple(row) if row else ("home", "")

    def set_dialog(self, uid, screen, revision):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO dialogs VALUES (?,?,?)", (uid, screen, revision))

    def mode(self, uid, clone=False, sample=None):
        with self.transaction() as db:
            self.account(db, uid)
            db.execute("UPDATE accounts SET clone_mode=?, sample=? WHERE uid=?", (clone, sample, uid))

    def use_standard_voice(self, uid):
        with self.transaction() as db:
            db.execute("UPDATE accounts SET clone_mode=0 WHERE uid=? AND clone_mode=1", (uid,))

    def select(self, uid, field, value):
        with self.transaction() as db:
            a = self.account(db, uid)
            if field == "plan":
                if value not in {"free", "credits", "subscription"}:
                    raise InputError("Выберите /plan free, /plan credits или /plan subscription.")
                if value == "subscription" and a["until_ts"] <= datetime.now(UTC).timestamp():
                    raise InputError("Подписка не активна. Тестовая покупка — /buy month.")
                db.execute("UPDATE accounts SET plan=?, voice=?, clone_mode=0 WHERE uid=?",
                           (value, DEFAULT_VOICE if value == "free" else a["voice"], uid))
            elif field == "voice":
                allowed = FREE_VOICES if a["plan"] == "free" else VOICES
                if value not in allowed:
                    raise InputError("Доступные голоса для /voice — " + ", ".join(allowed))
                db.execute("UPDATE accounts SET voice=?, clone_mode=0 WHERE uid=?", (value, uid))
            else:
                raise ValueError(field)

    @staticmethod
    def extend(db, uid, until_ts, days=None):
        start = max(datetime.now(UTC), datetime.fromtimestamp(until_ts, UTC))
        end = month_later(start) if days is None else start + timedelta(days=days)
        db.execute("UPDATE accounts SET until_ts=?, plan='subscription' WHERE uid=?", (int(end.timestamp()), uid))

    @staticmethod
    def price(product, discount):
        return PRODUCT_PRICES[product] * (100 - discount) // 100

    def purchase(self, uid, operation, product):
        if product not in {"credits", "month"}:
            raise InputError("Тестовые покупки: /buy credits — 100 кредитов за 100 тестовых единиц, "
                             "/buy month — месяц за 300. Реальные деньги не списываются.")
        with self.transaction() as db:
            a = self.account(db, uid)
            previous = db.execute("SELECT price FROM purchases WHERE operation=?", (operation,)).fetchone()
            if previous:
                return previous["price"]
            price = self.price(product, a["discount"])
            db.execute("INSERT INTO purchases VALUES (?,?,?,?,?)", (operation, uid, product, price, a["discount"]))
            db.execute("UPDATE accounts SET discount=0 WHERE uid=?", (uid,))
            if product == "credits":
                db.execute("INSERT INTO ledger VALUES (?,?,100)", (operation, uid))
                db.execute("UPDATE accounts SET plan='credits' WHERE uid=?", (uid,))
            else:
                self.extend(db, uid, a["until_ts"])
            return price

    def add_promo(self, code, kind, amount):
        if kind not in {"credits", "days", "discount"} or not 1 <= amount <= (100 if kind == "discount" else 36500):
            raise ValueError("Некорректный тип или номинал промокода.")
        if not code.strip() or len(code.split()) != 1:
            raise ValueError("Укажите один непустой код без пробелов.")
        with self.transaction() as db:
            db.execute("INSERT INTO promos VALUES (?,?,?)", (code.strip().upper(), kind, amount))

    def redeem(self, uid, code):
        code = code.strip().upper()
        with self.transaction() as db:
            a = self.account(db, uid)
            promo = db.execute("SELECT * FROM promos WHERE code=?", (code,)).fetchone()
            if not promo:
                raise InputError("Промокод не найден. Введите /promo КОД.")
            if not db.execute("INSERT OR IGNORE INTO redemptions VALUES (?,?)", (uid, code)).rowcount:
                raise InputError("Вы уже использовали этот промокод.")
            kind, amount = promo["kind"], promo["amount"]
            if kind == "credits":
                db.execute("INSERT INTO ledger VALUES (?,?,?)", (f"promo:{uid}:{code}", uid, amount))
                return f"Начислено кредитов: {amount}. Для оплаты ими выберите /plan credits."
            if kind == "discount":
                if a["discount"]:
                    raise InputError("Сначала используйте действующую скидку.")
                db.execute("UPDATE accounts SET discount=? WHERE uid=?", (amount, uid))
                return f"Скидка на следующую тестовую покупку — {amount}%."
            self.extend(db, uid, a["until_ts"], amount)
            return f"Подписка продлена на {amount} дн."

    def begin(self, job_id, uid, service, remote, timeout):
        now = datetime.now(UTC)
        day = now.date().isoformat()
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
                return None
            a = self.account(db, uid)
            if db.execute("SELECT 1 FROM jobs WHERE uid=? AND state NOT IN ('done','failed')", (uid,)).fetchone():
                raise InputError("Предыдущий запрос ещё обрабатывается.")
            plan, voice = a["plan"], a["voice"]
            usage = db.execute("""SELECT count(*), coalesce(sum(used_ms),0) FROM jobs
                WHERE uid=? AND service=? AND plan=? AND day=? AND state='done'""",
                               (uid, service, plan, day)).fetchone()
            if plan == "free":
                if service == "clone":
                    raise InputError("Клонирование доступно за кредиты или по подписке. См. /plans.")
                if usage[0] >= 2:
                    raise InputError("Два бесплатных запроса на сегодня использованы. См. /plans.")
                max_ms = 30_000
            elif plan == "subscription":
                if a["until_ts"] <= now.timestamp():
                    raise InputError("Подписка закончилась. Выберите /plan free или продлите её через /buy month.")
                max_ms = DAILY_MS[service] - usage[1]
            else:
                max_ms = self.balance(db, uid) // 10 * BLOCK_MS[service]
            if max_ms <= 0:
                raise InputError("Недостаточно кредитов или исчерпан дневной лимит. См. /plans.")
            db.execute("""INSERT INTO jobs(id,uid,service,plan,day,max_ms,voice,deadline,remote,state)
                          VALUES (?,?,?,?,?,?,?,?,?,'staging')""",
                       (job_id, uid, service, plan, day, max_ms, voice, int(now.timestamp())+timeout, remote))
            return dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def finish(self, job_id, duration_ms):
        with self.transaction() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job["state"] in {"done", "failed"}:
                return
            if not 0 < duration_ms <= job["max_ms"]:
                raise ValueError("Result exceeds the authorized duration")
            if job["plan"] == "credits":
                block = BLOCK_MS[job["service"]]
                cost = 10 * ((duration_ms + block - 1) // block)
                db.execute("INSERT INTO ledger VALUES (?,?,?)", (job_id, job["uid"], -cost))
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


if __name__ == "__main__":
    import os
    from dotenv import load_dotenv

    load_dotenv(PROJECT / ".env")
    parser = argparse.ArgumentParser(description="Создать промокод Telegram-бота")
    parser.add_argument("code")
    parser.add_argument("kind", choices=("credits", "discount", "days"))
    parser.add_argument("amount", type=int)
    args = parser.parse_args()
    Store(os.getenv("BOT_DB_PATH", DEFAULT_DB)).add_promo(args.code, args.kind, args.amount)
