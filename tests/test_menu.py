import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram_bot import COMMANDS, VoiceBot
from billing import Store


class TelegramMenu(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "menu.db")
        self.bot = VoiceBot(self.store, None, None, 100, 60)
        self.context = SimpleNamespace(args=[], application=Mock(), bot=SimpleNamespace(id=123))
        self.uid = 10

    async def send(self, text, **media):
        message = SimpleNamespace(text=text, chat=SimpleNamespace(type="private"), chat_id=self.uid,
                                  message_id=1, reply_text=AsyncMock(), **({"voice": None, "audio": None,
                                  "video": None, "document": None} | media))
        update = SimpleNamespace(message=message)
        if text and text.startswith("/"):
            self.context.args = text.split()[1:]
            await self.bot.command(update, self.context)
        else:
            await self.bot.receive(update, self.context)
        self.message = message
        call = message.reply_text.await_args
        if call:
            self.markup = call.kwargs.get("reply_markup")
            return call.args[0]

    def button(self, label):
        return next(b.callback_data for row in self.markup.inline_keyboard for b in row if b.text == label)

    async def tap(self, label=None, *, data=None):
        query = SimpleNamespace(message=self.message, data=data or self.button(label),
                                from_user=SimpleNamespace(id=self.uid), answer=AsyncMock(),
                                edit_message_text=AsyncMock(), edit_message_reply_markup=AsyncMock())
        await self.bot.menu.callback(SimpleNamespace(callback_query=query), self.context)
        call = query.edit_message_text.await_args
        if call:
            self.markup = call.kwargs["reply_markup"]
            return call.args[0]
        return query

    async def test_main_layout_and_services(self):
        await self.send("/start")
        self.assertEqual(self.markup, self.bot.menu.keyboard)
        self.assertEqual([[b.text for b in row] for row in self.bot.menu.keyboard.keyboard], [
            ["Озвучить", "Субтитры"],
            ["Ваш аккаунт", "О сервисе"],
        ])
        self.assertTrue(self.bot.menu.keyboard.is_persistent)
        self.assertIn("SRT", await self.send("Субтитры"))
        self.assertIn("MP4", await self.send("ошибка"))
        self.assertIn("MP3", await self.send("Озвучить"))
        await self.tap("Выбрать голос")
        self.assertEqual([b.text for b in self.markup.inline_keyboard[0]], ["vivian", "serena", "uncle_fu"])
        await self.tap("serena")
        self.assertEqual(self.store.profile(self.uid)["voice"], "serena")
        await self.send("О сервисе")
        self.assertIn("30 с", await self.tap("Бесплатные лимиты"))
        self.assertIn("субтитры", await self.tap("Назад"))
        await self.tap("Главное меню")
        self.assertEqual(self.message.reply_text.await_args.kwargs["reply_markup"], self.bot.menu.keyboard)
        self.context.application.create_task.assert_not_called()

    def enable_free_cloning(self):
        with patch.dict(os.environ, BOT_FREE_CLONE_PER_DAY="1"):
            self.store = Store(self.store.path)
        self.bot = VoiceBot(self.store, None, None, 100, 60)

    async def test_published_commands_follow_enabled_services(self):
        api = AsyncMock()
        app = SimpleNamespace(bot=api)
        await self.bot.start(app)
        names = dict(api.set_my_commands.await_args.args[0])
        self.assertIn("limits", names)
        self.assertTrue({"buy", "promo", "plan", "clone"}.isdisjoint(names))
        self.enable_free_cloning()
        await self.bot.start(app)
        self.assertIn("clone", dict(api.set_my_commands.await_args.args[0]))

    async def test_service_buttons_submit_the_selected_service(self):
        def capture(task, update):
            task.close()  # Stop before Telegram download or model execution.

        self.context.application.create_task.side_effect = capture
        self.enable_free_cloning()
        await self.send("Создать клон голоса")
        await self.send(None, voice=SimpleNamespace(file_id="sample", file_size=10))
        await self.send("Озвучьте это")
        job, = self.store.pending()
        self.assertEqual(job["service"], "clone")
        self.store.transition(job["id"], "staging", "failed")
        # Telegram gives each subsequent input its own message ID.
        await self.send("Субтитры")
        self.message.message_id = 2
        self.message.text = None
        self.message.video = SimpleNamespace(file_name="clip.mp4", mime_type="video/mp4", file_size=10)
        await self.bot.receive(SimpleNamespace(message=self.message), self.context)
        job, = self.store.pending()
        self.assertEqual(job["service"], "subtitles")

    async def test_obsolete_purchase_buttons_and_promo_input(self):
        self.assertTrue({"buy", "plan", "promo"}.isdisjoint(name for name, _ in COMMANDS))
        await self.send("/menu")
        revision = "0" * 16
        for action in ("confirm", "plan.credits", "offer.month"):
            self.store.set_dialog(self.uid, "offer.month", revision)
            await self.tap(data=f"nav:{revision}:{action}")
            self.assertEqual(self.store.dialog(self.uid)[0], "home")
        self.store.set_dialog(self.uid, "promo", revision)
        await self.send("OLD_CODE")
        await self.send("Купить кредиты/подписку")
        self.context.application.create_task.assert_not_called()
        self.assertEqual(self.store.remaining_today(self.uid)["speech"], 2)

    async def test_quota_display_matches_edited_settings_and_usage(self):
        with patch.dict(os.environ, BOT_FREE_SPEECH_PER_DAY="3", BOT_FREE_SPEECH_SECONDS="42",
                        BOT_FREE_VOICES="eric,ryan"):
            self.store = Store(self.store.path)
        self.bot = VoiceBot(self.store, None, None, 100, 60)
        job = self.store.begin("first", self.uid, "speech", False, 60)
        self.assertEqual(job["max_ms"], 42000)
        self.store.finish("first", 1000)
        self.assertIn("2 из 3, до 42 с", await self.send("/limits"))
        await self.send("/voice")
        self.assertEqual([b.text for b in self.markup.inline_keyboard[0]], ["eric", "ryan"])

    async def test_clone_sample_and_switching_sections(self):
        self.assertIn("недоступна", await self.send("Создать клон голоса"))
        await self.send("случайный текст")
        self.context.application.create_task.assert_not_called()
        self.enable_free_cloning()
        self.assertIn("5–15", await self.send("Создать клон голоса"))
        await self.send(None, voice=SimpleNamespace(file_id="sample1", file_size=10))
        self.assertEqual(self.store.profile(self.uid)["sample"], "sample1")
        await self.send("Озвучить")
        self.assertFalse(self.store.profile(self.uid)["clone_mode"])
        self.assertIn("из вашего образца", await self.send("Создать клон голоса"))
        await self.tap("Заменить образец")
        self.assertIsNone(self.store.profile(self.uid)["sample"])
        await self.send("Ваш аккаунт")
        await self.send("/menu")
        self.assertEqual(self.store.dialog(self.uid)[0], "home")
        self.context.application.create_task.assert_not_called()
