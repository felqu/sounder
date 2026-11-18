"""Telegram interface for speech synthesis and video subtitles."""

import asyncio
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from dotenv import load_dotenv
from telegram import Message
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest, Forbidden
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from billing import DEFAULT_DB, InputError, Store
from bot_media import run_job, speech_text
from sqs_rpc import MAX_OUTPUT, SqsRpc, correlation
from voice import PROJECT


HELP = (
    "Пришлите текст или файл .txt в UTF-8 — я верну озвучку в MP3.\n\n"
    "Для субтитров пришлите видео MP4 или MOV — вы получите файл SRT.\n\n"
    "Чтобы озвучить текст своим голосом, нажмите /clone. "
    "Вернуться к обычному голосу можно командой /speak.\n\nТарифы — /plans, баланс — /balance, выбор голоса — /voice."
)
SAMPLE_PROMPT = (
    "Запишите 5–15 секунд своим голосом или пришлите аудиофайл с чистой речью. "
    "Затем я попрошу текст для озвучки."
)
COMMANDS = [
    ("plans", "Условия тарифов"),
    ("plan", "Выбрать free, credits или subscription"),
    ("balance", "Баланс, тариф и срок подписки"),
    ("voice", "Выбрать голос"),
    ("buy", "Тестовая покупка кредитов или подписки"),
    ("promo", "Активировать промокод"),
    ("start", "Как пользоваться ботом"),
    ("speak", "Озвучить текст обычным голосом"),
    ("subtitles", "Получить SRT из MP4 или MOV"),
    ("clone", "Озвучить текст своим голосом"),
]


def content_kind(message: Message) -> str | None:
    if message.text:
        return "text"
    if message.audio or message.voice:
        return "sample"
    file = message.video or message.document
    if file is None:
        return None
    ext = Path(file.file_name or "").suffix.lower()
    mime = file.mime_type or ("video/mp4" if message.video else "")
    if ext in {".mp4", ".mov"} or (not ext and mime in {"video/mp4", "video/quicktime"}):
        return "video"
    if ext == ".txt" or (not ext and mime == "text/plain"):
        return "text"
    audio_formats = {".wav", ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".flac", ".aac", ".webm"}
    if ext in audio_formats or mime.startswith("audio/"):
        return "sample"
    return None


def check_size(size: int | None) -> None:
    if size and size > FileSizeLimit.FILESIZE_DOWNLOAD:
        raise InputError("Этот файл больше 20 МБ. Пришлите файл меньшего размера.")


async def download(context: ContextTypes.DEFAULT_TYPE, file_id: str, destination: Path) -> None:
    file = await context.bot.get_file(file_id)
    check_size(file.file_size)
    await file.download_to_drive(destination, read_timeout=120)


PLANS = (
    "Бесплатно — ежедневно 2 обычные озвучки и 2 расшифровки, до 30 с каждая. "
    "Три голоса, стандартная скорость.\n"
    "Кредиты — 10 за каждые начатые 90 с озвучки или субтитров, либо 60 с клонирования.\n"
    "Подписка на месяц — ежедневно по 10 мин обычной озвучки и субтитров, 5 мин клонирования.\n"
    "Платные тарифы открывают все стандартные голоса. Сутки считаются по UTC.\n"
    "Выбор тарифа: /plan free, /plan credits, /plan subscription. Тестовая покупка — /buy."
)


class VoiceBot:
    def __init__(self, store, worker, rpc, text_limit, timeout):
        self.store = store
        self.worker = worker
        self.rpc = rpc
        self.text_limit = text_limit
        self.timeout = timeout
        self.slot = asyncio.Semaphore(4 if rpc else 1)
        self.tasks = []
        self.delivering = set()

    async def start(self, app):
        await app.bot.set_my_commands(COMMANDS)
        for job in self.store.pending():
            if job["state"] == "staging" or not (job["remote"] and self.rpc):
                self.store.transition(job["id"], job["state"], "failed")
                if job["remote"] and self.rpc:
                    await self.cleanup(job["id"])
                await self.notify(app, job, "Запрос прерван перезапуском. Отправьте материал ещё раз.")
        if self.rpc:
            self.tasks = [asyncio.create_task(self.dispatch(app)), asyncio.create_task(self.listen(app))]

    async def stop(self, app):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def command(self, update, context):
        message = update.message
        uid = message.chat_id
        cmd = message.text.split()[0].split("@")[0].lower()
        arg = " ".join(context.args)
        try:
            if cmd == "/plans":
                reply = PLANS
            elif cmd == "/balance":
                account, balance = self.store.profile(uid)
                until = datetime.fromtimestamp(account["until_ts"], UTC).strftime("%d.%m.%Y %H:%M UTC")
                reply = (f"Кредиты: {balance}. Тариф: {account['plan']}. Голос: {account['voice']}. "
                         f"Скидка: {account['discount']}%.")
                if account["until_ts"]:
                    reply += f" Подписка до {until}."
            elif cmd in {"/plan", "/voice"}:
                self.store.select(uid, cmd[1:], arg.lower())
                reply = f"Выбран тариф {arg}." if cmd == "/plan" else f"Выбран голос {arg}."
            elif cmd == "/promo":
                reply = self.store.redeem(uid, arg)
            elif cmd == "/buy":
                price = self.store.purchase(uid, f"buy:{uid}:{message.message_id}", arg.lower())
                reply = f"Тестовая покупка выполнена за {price} тестовых единиц. Баланс и тариф — /balance."
            elif cmd == "/clone":
                account, balance = self.store.profile(uid)
                if account["plan"] == "free" or (account["plan"] == "credits" and balance < 10):
                    raise InputError("Для клонирования выберите платный тариф с доступными минутами. См. /plans.")
                if account["plan"] == "subscription" and account["until_ts"] <= time.time():
                    raise InputError("Подписка закончилась. Продлите её через /buy month.")
                self.store.mode(uid, clone=True)
                reply = SAMPLE_PROMPT
            else:
                self.store.mode(uid)
                reply = {"/subtitles": "Пришлите MP4 или MOV до 20 МБ для создания SRT.",
                         "/speak": "Пришлите текст или файл .txt в UTF-8 для озвучки."}.get(cmd, HELP)
        except InputError as error:
            reply = str(error)
        await message.reply_text(reply)

    async def receive(self, update, context):
        message = update.message
        uid = message.chat_id
        media = message.voice or message.audio or message.video or message.document
        kind = content_kind(message)
        try:
            if media:
                check_size(media.file_size)
            account, _ = self.store.profile(uid)
            sample = account["sample"]
            if account["clone_mode"] and sample is None:
                if kind != "sample":
                    raise InputError(SAMPLE_PROMPT)
                self.store.mode(uid, clone=True, sample=media.file_id)
                await message.reply_text("Образец принят. Пришлите текст или .txt для озвучки своим голосом.")
                return
            if kind not in {"text", "video"}:
                raise InputError(HELP)
            service = "subtitles" if kind == "video" else ("clone" if sample else "speech")
            job_id = uuid5(NAMESPACE_URL, f"telegram:{context.bot.id}:{uid}:{message.message_id}").hex
            job = self.store.begin(job_id, uid, service, bool(self.rpc), self.timeout)
            if job:
                context.application.create_task(self.process(job, message, context, media, sample), update=update)
        except InputError as error:
            await message.reply_text(str(error))

    async def process(self, job, message, context, media, sample):
        try:
            await message.reply_text("Готовлю субтитры…" if job["service"] == "subtitles" else "Готовлю озвучку…")
            async with self.slot:
                with TemporaryDirectory(prefix="telegram-voice-") as tmp:
                    folder = Path(tmp)
                    source = folder / "source"
                    if media:
                        await download(context, media.file_id, source)
                    if job["service"] != "subtitles":
                        text = speech_text(message.text or source, self.text_limit)
                        source.write_text(text, encoding="utf-8")
                    if job["service"] == "clone":
                        await download(context, sample, folder / "sample")
                    if self.rpc:
                        await asyncio.to_thread(self.rpc.put, job["id"], folder)
                        self.store.transition(job["id"], "staging", "queued")
                    else:
                        loop = asyncio.get_running_loop()
                        path, ms = await loop.run_in_executor(self.worker, run_job, job, folder)
                        await self.deliver(context.bot, job, path, ms)
        except Exception as exc:
            self.store.transition(job["id"], "staging", "failed")
            if self.rpc:
                await self.cleanup(job["id"])
            if not isinstance(exc, InputError):
                logging.exception("Ошибка запроса %s", job["id"])
            await message.reply_text(str(exc) if isinstance(exc, InputError) else "Обработка не удалась. Попробуйте ещё раз.")

    async def deliver(self, bot, job, path, ms):
        if not 0 < ms <= job["max_ms"]:
            raise InputError("Результат превышает доступную длительность.")
        if path.stat().st_size > MAX_OUTPUT:
            raise InputError("Результат больше 50 МБ. Разделите материал на части.")
        if job["service"] == "subtitles":
            await bot.send_document(job["uid"], document=path, filename="subtitles.srt", write_timeout=120)
        else:
            await bot.send_audio(job["uid"], audio=path, filename="speech.mp3", title="Озвучка", write_timeout=120)
        self.store.finish(job["id"], ms)

    async def cleanup(self, job_id):
        try:
            await asyncio.to_thread(self.rpc.cleanup, job_id)
        except Exception:
            logging.exception("Очистку %s завершит правило S3 Lifecycle", job_id)

    @staticmethod
    async def notify(app, job, text):
        try:
            await app.bot.send_message(job["uid"], text)
        except Exception:
            logging.exception("Не удалось отправить уведомление о запросе %s", job["id"])

    async def dispatch(self, app):
        while True:
            try:
                await self.dispatch_pending(app)
            except Exception:
                logging.exception("Ошибка проверки ожидающих заданий")
            await asyncio.sleep(2)

    async def dispatch_pending(self, app):
        for job in self.store.pending():
            if job["state"] == "staging" or job["id"] in self.delivering:
                continue
            if job["deadline"] <= time.time():
                if not self.store.transition(job["id"], job["state"], "failed"):
                    continue
                await self.cleanup(job["id"])
                await self.notify(app, job, "Истекло время ожидания. Запрос не оплачен. Попробуйте ещё раз.")
            elif job["state"] == "queued":
                try:
                    await asyncio.to_thread(self.rpc.submit, job)
                    self.store.transition(job["id"], "queued", "sent")
                except Exception:
                    logging.exception("Повтор отправки задания %s", job["id"])

    async def listen(self, app):
        while True:
            try:
                for message in await asyncio.to_thread(self.rpc.receive, self.rpc.replies):
                    await self.handle_reply(app, message)
            except Exception:
                logging.exception("Ошибка чтения ответа SQS")
                await asyncio.sleep(2)

    async def handle_reply(self, app, message):
        job_id = correlation(json.loads(message["Body"])["id"])
        job = self.store.lookup(job_id)
        if job and job["state"] in {"queued", "sent"} and job["deadline"] > time.time():
            self.delivering.add(job_id)
            try:
                with TemporaryDirectory(prefix="voice-reply-") as tmp:
                    path = Path(tmp) / ("subtitles.srt" if job["service"] == "subtitles" else "speech.mp3")
                    ms = await asyncio.to_thread(self.rpc.result, job_id, path)
                    await self.deliver(app.bot, job, path, ms)
            except (InputError, BadRequest, Forbidden) as exc:
                # The dispatcher can mark the job sent while a very fast reply is in flight.
                current = self.store.lookup(job_id)
                self.store.transition(job_id, current["state"], "failed")
                await self.notify(app, job, str(exc) if isinstance(exc, InputError) else "Telegram отклонил файл.")
            finally:
                self.delivering.discard(job_id)
        if job:
            await self.cleanup(job_id)
        await asyncio.to_thread(self.rpc.ack, self.rpc.replies, message)


def main() -> None:
    load_dotenv(PROJECT / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Укажите TELEGRAM_BOT_TOKEN в .env или в окружении процесса.")
    try:
        limit = int(os.getenv("BOT_MAX_TEXT_CHARS", "12000"))
        if limit < 1:
            raise ValueError
    except ValueError:
        raise SystemExit("BOT_MAX_TEXT_CHARS должен быть целым положительным числом.") from None

    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    mode = os.getenv("BOT_BACKEND", "local").lower()
    if mode not in {"local", "sqs"}:
        raise SystemExit("BOT_BACKEND должен быть local или sqs.")
    rpc = SqsRpc() if mode == "sqs" else None
    store = Store(os.getenv("BOT_DB_PATH", DEFAULT_DB))
    timeout = int(os.getenv("RPC_TIMEOUT_SECONDS", "1800"))
    if timeout <= 0:
        raise SystemExit("RPC_TIMEOUT_SECONDS должен быть положительным.")
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-inference") as worker:
        bot = VoiceBot(store, worker, rpc, limit, timeout)
        app = Application.builder().token(token).post_init(bot.start).post_stop(bot.stop).build()
        private = filters.ChatType.PRIVATE
        app.add_handler(CommandHandler([name for name, _ in COMMANDS], bot.command, filters=private))
        app.add_handler(MessageHandler(private & ~filters.COMMAND, bot.receive))
        app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
