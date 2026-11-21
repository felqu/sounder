"""Telegram interface for speech synthesis and video subtitles."""

import asyncio
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from dotenv import load_dotenv
from telegram import Message
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest, Forbidden
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from billing import DEFAULT_DB, InputError, Store
from bot_channels import CHECK, ChannelGate
from bot_menu import BotMenu, MAIN, SAMPLE_PROMPT
from bot_media import run_job, speech_text
from sqs_rpc import MAX_OUTPUT, SqsRpc, correlation
from voice import PROJECT


HELP = (
    "Пришлите текст или файл .txt в UTF-8 — я верну озвучку в MP3.\n\n"
    "Для субтитров пришлите видео MP4 или MOV — вы получите файл SRT.\n\n"
    "Чтобы озвучить текст своим голосом, нажмите /clone. "
    "Вернуться к обычному голосу можно командой /speak.\n\nТарифы — /plans, баланс — /balance, выбор голоса — /voice."
)
COMMANDS = [
    ("menu", "Открыть главное меню"),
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


class VoiceBot:
    def __init__(self, store, worker, rpc, text_limit, timeout, admin_ids=()):
        self.store = store
        self.menu = BotMenu(store)
        self.channels = ChannelGate(store, admin_ids)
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
        if cmd in {"/start", "/menu"}:
            if cmd == "/start":
                self.store.mode(uid)
            await self.menu.home(message)
            if cmd == "/start":
                await self.channels.allow(message, context.bot, at_start=True)
            return
        screens = {"/speak": "speech", "/subtitles": "subs", "/clone": "clone", "/plans": "plans",
                   "/balance": "account", "/plan": "tariffs", "/voice": "voices", "/buy": "shop", "/promo": "promo"}
        if not arg or cmd in {"/speak", "/subtitles", "/clone", "/plans", "/balance"}:
            if cmd in {"/speak", "/subtitles"}:
                self.store.mode(uid)
            await self.menu.show(message, screens[cmd], replace_sample=cmd == "/clone")
            return
        try:
            if cmd in {"/plan", "/voice"}:
                self.store.select(uid, cmd[1:], arg.lower())
                reply = f"Выбран тариф {arg}." if cmd == "/plan" else f"Выбран голос {arg}."
            elif cmd == "/promo":
                reply = self.store.redeem(uid, arg)
            else:
                price = self.store.purchase(uid, f"buy:{uid}:{message.message_id}", arg.lower())
                reply = f"Тестовая покупка выполнена за {price} тестовых единиц."
            await self.menu.home(message, reply)
        except InputError as error:
            await self.menu.show(message, screens[cmd], notice=str(error))

    async def receive(self, update, context):
        message = update.message
        uid = message.chat_id
        screen, _ = self.store.dialog(uid)
        if await self.menu.input(message, screen):
            return
        media = message.voice or message.audio or message.video or message.document
        kind = content_kind(message)
        try:
            if media:
                check_size(media.file_size)
            account, _ = self.store.profile(uid)
            if screen == "subs" and kind != "video":
                raise InputError("Пришлите видео MP4 или MOV. Для озвучки выберите «Озвучить».")
            if screen in {"speech", "clone"} and kind == "video":
                raise InputError("Для работы с видео выберите «Субтитры».")
            sample = account["sample"] if account["clone_mode"] else None
            if account["clone_mode"] and sample is None:
                if kind != "sample":
                    raise InputError(SAMPLE_PROMPT)
                if not await self.channels.allow(message, context.bot):
                    return
                self.store.mode(uid, clone=True, sample=media.file_id)
                await self.menu.show(message, "clone", notice="Образец принят.")
                return
            if kind not in {"text", "video"}:
                raise InputError(HELP)
            if not await self.channels.allow(message, context.bot):
                return
            service = "subtitles" if kind == "video" else ("clone" if sample else "speech")
            job_id = uuid5(NAMESPACE_URL, f"telegram:{context.bot.id}:{uid}:{message.message_id}").hex
            job = self.store.begin(job_id, uid, service, bool(self.rpc), self.timeout)
            if job:
                context.application.create_task(self.process(job, message, context, media, sample), update=update)
        except InputError as error:
            await message.reply_text(str(error))

    async def process(self, job, message, context, media, sample):
        try:
            status = "Готовлю субтитры…" if job["service"] == "subtitles" else "Готовлю озвучку…"
            await message.reply_text(status, reply_markup=MAIN)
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
    try:
        admin_ids = {int(item) for item in os.getenv("BOT_ADMIN_IDS", "").split(",") if item.strip()}
    except ValueError:
        raise SystemExit("BOT_ADMIN_IDS должен содержать числовые Telegram ID через запятую.") from None
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-inference") as worker:
        bot = VoiceBot(store, worker, rpc, limit, timeout, admin_ids)
        app = Application.builder().token(token).post_init(bot.start).post_stop(bot.stop).build()
        private = filters.ChatType.PRIVATE
        app.add_handler(CommandHandler("channels", bot.channels.admin, filters=private))
        app.add_handler(CallbackQueryHandler(bot.channels.recheck, pattern=f"^{CHECK}$"))
        app.add_handler(CommandHandler([name for name, _ in COMMANDS], bot.command, filters=private))
        app.add_handler(CallbackQueryHandler(bot.menu.callback, pattern=r"^nav:[0-9a-f]{16}:[a-z_.]+$"))
        app.add_handler(MessageHandler(private & ~filters.COMMAND, bot.receive))
        app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
