"""Telegram interface for local speech synthesis and video subtitles."""

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from telegram import Audio, Document, Message, Update, Video, Voice
from telegram.constants import FileSizeLimit
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from bot_media import InputError, make_speech, make_subtitles
from voice import PROJECT


HELP = (
    "Пришлите текст или файл .txt в UTF-8 — я верну озвучку в MP3.\n\n"
    "Для субтитров пришлите видео MP4 или MOV — вы получите файл SRT.\n\n"
    "Чтобы озвучить текст своим голосом, нажмите /clone. "
    "Вернуться к обычному голосу можно командой /speak."
)
SAMPLE_PROMPT = (
    "Запишите 5–15 секунд своим голосом или пришлите аудиофайл с чистой речью. "
    "Затем я попрошу текст для озвучки."
)
COMMANDS = [
    ("start", "Как пользоваться ботом"),
    ("speak", "Озвучить текст обычным голосом"),
    ("subtitles", "Получить SRT из MP4 или MOV"),
    ("clone", "Озвучить текст своим голосом"),
]
Media = Audio | Voice | Video | Document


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
    def __init__(self, worker: ThreadPoolExecutor, text_limit: int):
        self.worker = worker
        self.text_limit = text_limit
        self.busy: set[int] = set()
        # In clone mode None means we are waiting for the recording; otherwise keep only its Telegram ID.
        self.samples: dict[int, str | None] = {}
        self.slot = asyncio.Lock()

    async def command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        command = message.text.split()[0].split("@")[0].lower()
        chat = message.chat_id
        self.samples.pop(chat, None)
        if command == "/clone":
            self.samples[chat] = None
            reply = SAMPLE_PROMPT
        elif command == "/subtitles":
            reply = "Пришлите MP4 или MOV до 20 МБ как видео или как файл. Я извлеку субтитры в SRT."
        elif command == "/speak":
            reply = "Пришлите текст или файл .txt в UTF-8 для озвучки обычным голосом."
        else:
            reply = HELP
        await message.reply_text(reply)

    async def receive(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        chat = message.chat_id
        if chat in self.busy:
            await message.reply_text("Предыдущий запрос ещё обрабатывается. Дождитесь результата и отправьте следующий.")
            return
        kind = content_kind(message)
        media = message.voice or message.audio or message.video or message.document
        if media:
            try:
                check_size(media.file_size)
            except InputError as error:
                await message.reply_text(str(error))
                return
        if chat in self.samples and self.samples[chat] is None:
            if kind == "sample":
                self.samples[chat] = media.file_id
                await message.reply_text("Образец принят. Пришлите текст или .txt для озвучки своим голосом.")
            else:
                await message.reply_text(SAMPLE_PROMPT + " Для обычной озвучки нажмите /speak.")
            return
        if kind not in {"text", "video"}:
            await message.reply_text(HELP)
            return

        self.busy.add(chat)
        context.application.create_task(
            self.process(message, context, kind, media, self.samples.get(chat)), update=update,
        )

    async def process(
        self, message: Message, context: ContextTypes.DEFAULT_TYPE, kind: str,
        media: Media | None, sample_id: str | None,
    ) -> None:
        try:
            await message.reply_text("Готовлю субтитры…" if kind == "video" else "Готовлю озвучку…")
            # Queue before downloading so waiting jobs hold no local media.
            async with self.slot:
                with TemporaryDirectory(prefix="telegram-voice-") as directory:
                    folder = Path(directory)
                    source = folder / "upload"
                    if media:
                        await download(context, media.file_id, source)
                    loop = asyncio.get_running_loop()
                    if kind == "video":
                        srt = await loop.run_in_executor(self.worker, make_subtitles, source, folder)
                        await message.reply_document(document=srt, filename="subtitles.srt", write_timeout=120)
                    else:
                        reference = None
                        if sample_id:
                            reference = folder / "sample-upload"
                            await download(context, sample_id, reference)
                        audio = await loop.run_in_executor(
                            self.worker, make_speech, message.text or source, reference, folder, self.text_limit,
                        )
                        if audio.stat().st_size > FileSizeLimit.FILESIZE_UPLOAD:
                            raise InputError("Озвучка больше 50 МБ. Разделите текст на части и отправьте по очереди.")
                        await message.reply_audio(audio=audio, title="Озвучка", write_timeout=120)
        except InputError as error:
            await message.reply_text(str(error))
        except Exception:
            logging.exception("Не удалось выполнить запрос Telegram")
            await message.reply_text("Обработка не удалась. Попробуйте ещё раз. Подробности записаны в журнал бота.")
        finally:
            self.busy.discard(message.chat_id)


async def register_commands(application: Application) -> None:
    await application.bot.set_my_commands(COMMANDS)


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
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-inference") as worker:
        bot = VoiceBot(worker, limit)
        app = Application.builder().token(token).post_init(register_commands).build()
        private = filters.ChatType.PRIVATE
        app.add_handler(CommandHandler([name for name, _ in COMMANDS], bot.command, filters=private))
        app.add_handler(MessageHandler(private & ~filters.COMMAND, bot.receive))
        app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
