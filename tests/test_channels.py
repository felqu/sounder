import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import Forbidden, TimedOut

from billing import Store
from bot_channels import CHECK
from telegram_bot import VoiceBot


class ChannelChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "bot.db"
        self.store = Store(self.path)
        self.uid, self.admin_id = 42, 19
        self.app = VoiceBot(self.store, None, None, 100, 60, {self.admin_id})
        self.api = SimpleNamespace(id=55, get_chat_member=AsyncMock(), get_chat=AsyncMock())
        self.ctx = SimpleNamespace(bot=self.api, application=Mock(), args=[])
        self.a = {"id": -1001, "title": "Первый", "url": "https://t.me/first"}
        self.b = {"id": -1002, "title": "Второй", "url": "https://t.me/+secret"}
        self.message = SimpleNamespace(chat_id=self.uid, chat=SimpleNamespace(type="private"),
                                       from_user=SimpleNamespace(id=self.uid), text="Текст", message_id=1,
                                       audio=None, voice=None, document=None, video=None, reply_text=AsyncMock())
        self.update = SimpleNamespace(message=self.message)

    def publish(self, *channels, on_start=False):
        self.store.publish_channels(None, on_start, channels)

    async def admin(self, *args):
        self.ctx.args = list(args)
        await self.app.channels.admin(self.update, self.ctx)
        return self.message.reply_text.await_args.args[0]

    async def test_admin_publishes_complete_validated_list(self):
        await self.admin("now", "start", "@first")
        self.api.get_chat.assert_not_awaited()
        self.assertEqual(self.store.channel_rules(), [])
        self.message.from_user.id = self.message.chat_id = self.admin_id
        public = SimpleNamespace(type="channel", username="first", title="Первый", id=-1001)
        private = SimpleNamespace(type="channel", username=None, title="Второй", id=-1002,
                                  invite_link=self.b["url"])
        self.api.get_chat.side_effect = [public, private]
        self.api.get_chat_member.return_value = SimpleNamespace(status="administrator")
        self.assertIn("применены", await self.admin("now", "start", "@first", "-1002"))
        self.assertEqual(self.store.required_channels(self.uid, at_start=True), [self.a, self.b])
        self.assertIn("Первый", await self.admin())

        self.api.get_chat.side_effect = [public, Forbidden("no access")]
        await self.admin("now", "request", "@first", "@other")
        self.assertEqual(self.store.required_channels(self.uid), [self.a, self.b])
        await self.admin("now", "off")
        self.assertEqual(self.store.required_channels(self.uid), [])

    async def test_schedule_replacement_restart_and_cutover(self):
        start = 1_800_000_000
        cutover = start + 3600
        self.message.from_user.id = self.message.chat_id = self.admin_id
        when = datetime.fromtimestamp(cutover, UTC).strftime("%Y-%m-%dT%H:%M")
        with patch("billing.time.time", return_value=start):
            self.publish(self.a)
            self.store.publish_channels(cutover, True, [self.b])
            self.assertIn("запланирована", await self.admin(when, "off"))
            self.assertEqual(len(self.store.channel_rules()), 2)
            self.assertIn("отменена", await self.admin("cancel"))
            self.assertEqual(len(self.store.channel_rules()), 1)
            self.store.publish_channels(cutover, True, [self.b])
        reopened = Store(self.path)
        with patch("billing.time.time", return_value=cutover - 1):
            self.assertEqual(reopened.required_channels(self.uid), [self.a])
            self.assertEqual(reopened.required_channels(self.uid, at_start=True), [])
        with patch("billing.time.time", return_value=cutover):
            self.assertEqual(reopened.required_channels(self.uid, at_start=True), [self.b])

    async def test_purchase_and_active_subscription_exemptions(self):
        self.publish(self.a)
        self.store.add_promo("gift", "credits", 10)
        self.store.redeem(self.uid, "gift")
        self.assertEqual(self.store.required_channels(self.uid), [self.a])
        self.store.add_promo("day", "days", 1)
        self.store.redeem(self.uid, "day")
        self.store.select(self.uid, "plan", "free")
        self.assertTrue(await self.app.channels.allow(self.message, self.api))
        self.api.get_chat_member.assert_not_awaited()
        until = self.store.profile(self.uid)[0]["until_ts"]
        with patch("billing.time.time", return_value=until):
            self.assertEqual(self.store.required_channels(self.uid), [self.a])
        for uid, product in [(5, "credits"), (6, "month")]:
            self.store.purchase(uid, product, product)
            self.store.select(uid, "plan", "free")
            with patch("billing.time.time", return_value=until + 366 * 86400):
                self.assertEqual(self.store.required_channels(uid), [])

    async def test_direct_requests_and_recheck_use_current_membership(self):
        self.publish(self.a, self.b)
        self.api.get_chat_member.side_effect = [SimpleNamespace(status="member"), SimpleNamespace(status="left")]
        await self.app.receive(self.update, self.ctx)
        self.assertEqual(self.store.pending(), [])
        call = self.message.reply_text.await_args
        markup = call.kwargs["reply_markup"]
        self.assertEqual([row[0].url for row in markup.inline_keyboard], [self.b["url"], None])
        self.assertEqual(markup.inline_keyboard[-1][0].callback_data, CHECK)

        self.publish(self.a)
        self.message.text, self.message.reply_markup = call.args[0], markup
        query = SimpleNamespace(message=self.message, from_user=self.message.from_user, answer=AsyncMock(),
                                edit_message_text=AsyncMock())
        callback = SimpleNamespace(callback_query=query)
        self.api.get_chat_member.side_effect = [TimedOut(), SimpleNamespace(status="creator")]
        await self.app.channels.recheck(callback, self.ctx)
        self.assertIn("Telegram", query.edit_message_text.await_args.args[0])
        await self.app.channels.recheck(callback, self.ctx)
        self.api.get_chat_member.assert_awaited_with(self.a["id"], self.uid)
        self.assertIn("продолжить", query.edit_message_text.await_args.args[0])

        self.message.text = None
        self.message.video = SimpleNamespace(file_name="test.mp4", file_size=10, mime_type="video/mp4")
        self.api.get_chat_member.side_effect = [TimedOut(), SimpleNamespace(status="kicked"),
                                               SimpleNamespace(status="member")]
        for _ in range(2):
            await self.app.receive(self.update, self.ctx)
            self.assertEqual(self.store.pending(), [])
            self.ctx.application.create_task.assert_not_called()
        self.ctx.application.create_task.side_effect = lambda task, update: task.close()
        await self.app.receive(self.update, self.ctx)
        self.assertEqual(self.store.pending()[0]["service"], "subtitles")

    async def test_start_trigger_and_purchase_while_blocked(self):
        self.publish(self.a)
        self.message.text = "/start"
        await self.app.command(self.update, self.ctx)
        self.api.get_chat_member.assert_not_awaited()
        self.publish(self.a, on_start=True)
        self.api.get_chat_member.return_value = SimpleNamespace(status="left")
        await self.app.command(self.update, self.ctx)
        self.assertIn("подпишитесь", self.message.reply_text.await_args.args[0])
        self.message.text = "/buy credits"
        self.ctx.args = ["credits"]
        await self.app.command(self.update, self.ctx)
        self.assertEqual(self.store.required_channels(self.uid), [])
