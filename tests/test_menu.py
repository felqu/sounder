import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bot_menu import MAIN
from telegram_bot import VoiceBot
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
        self.assertEqual(self.markup, MAIN)
        self.assertEqual([[b.text for b in row] for row in MAIN.keyboard], [
            ["Озвучить", "Субтитры", "Создать клон голоса"],
            ["Ваш аккаунт", "Купить кредиты/подписку", "О сервисе"],
        ])
        self.assertTrue(MAIN.is_persistent)
        self.assertIn("SRT", await self.send("Субтитры"))
        self.assertIn("MP4", await self.send("ошибка"))
        self.assertIn("MP3", await self.send("Озвучить"))
        await self.tap("Выбрать голос")
        self.assertEqual([b.text for b in self.markup.inline_keyboard[0]], ["vivian", "serena", "uncle_fu"])
        await self.tap("serena")
        self.assertEqual(self.store.profile(self.uid)[0]["voice"], "serena")
        await self.send("О сервисе")
        self.assertIn("30 с", await self.tap("Условия тарифов"))
        self.assertIn("субтитры", await self.tap("Назад"))
        await self.tap("Главное меню")
        self.assertEqual(self.message.reply_text.await_args.kwargs["reply_markup"], MAIN)
        self.context.application.create_task.assert_not_called()

    async def test_service_buttons_submit_the_selected_service(self):
        def capture(task, update):
            task.close()  # Stop before Telegram download or model execution.

        self.context.application.create_task.side_effect = capture
        self.store.purchase(self.uid, "test", "credits")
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

    async def test_promo_restart_purchase_replay_and_plan(self):
        await self.send("Ваш аккаунт")
        await self.tap("Ввести промокод")
        self.store.add_promo("SALE", "discount", 25)
        self.bot = VoiceBot(Store(self.store.path), None, None, 100, 60)
        self.assertIn("не найден", await self.send("TYPO"))
        self.assertIn("25%", await self.send("SALE"))
        await self.send("Купить кредиты/подписку")
        self.assertIn("75 тестовых", await self.tap("100 кредитов"))
        confirm = self.button("Подтвердить покупку")
        await self.tap("Назад")
        await self.tap(data=confirm)
        self.assertEqual(self.store.profile(self.uid)[1], 0)
        await self.tap("100 кредитов")
        confirm = self.button("Подтвердить покупку")
        await self.tap(data=confirm)
        stale = await self.tap(data=confirm)
        stale.answer.assert_awaited_once()
        self.assertEqual(self.store.profile(self.uid)[1], 100)
        await self.send("Ваш аккаунт")
        await self.tap("Выбрать тариф")
        await self.tap("Бесплатный")
        self.assertEqual(self.store.profile(self.uid)[0]["plan"], "free")
        self.context.application.create_task.assert_not_called()

    async def test_clone_sample_and_switching_sections(self):
        self.assertIn("10 кредитов", await self.send("Создать клон голоса"))
        await self.send("случайный текст")
        self.context.application.create_task.assert_not_called()
        await self.send("Купить кредиты/подписку")
        await self.tap("Подписка на месяц")
        await self.tap("Подтвердить покупку")
        self.assertIn("5–15", await self.send("Создать клон голоса"))
        await self.send(None, voice=SimpleNamespace(file_id="sample1", file_size=10))
        self.assertEqual(self.store.profile(self.uid)[0]["sample"], "sample1")
        await self.send("Озвучить")
        self.assertFalse(self.store.profile(self.uid)[0]["clone_mode"])
        self.assertIn("из вашего образца", await self.send("Создать клон голоса"))
        await self.tap("Заменить образец")
        self.assertIsNone(self.store.profile(self.uid)[0]["sample"])
        await self.send("Ваш аккаунт")
        await self.tap("Ввести промокод")
        await self.send("/menu")
        self.assertEqual(self.store.dialog(self.uid)[0], "home")
        self.context.application.create_task.assert_not_called()
