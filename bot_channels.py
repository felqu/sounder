"""Required Telegram channel membership and administrator publications."""

import logging
import re
from datetime import UTC, datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError

from billing import InputError

CHECK = "channels:check"
ADMIN_HELP = (
    "Укажите полный список каналов через пробел. Для закрытого канала укажите его ID.\n"
    "/channels now request @channel — проверять перед запросом\n"
    "/channels now start @channel — проверять также при /start\n"
    "/channels ГГГГ-ММ-ДДTЧЧ:ММ start @channel — применить в указанное время UTC\n"
    "/channels now off — отключить проверку\n"
    "/channels cancel — отменить запланированное изменение"
)
ADMINS = {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR}


def publication_time(value):
    if value == "now":
        return None
    try:
        date = datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC)
    except ValueError:
        raise InputError("Укажите now или дату в формате ГГГГ-ММ-ДДTЧЧ:ММ по UTC.") from None
    return int(date.timestamp())


async def resolve_channels(bot, references):
    channels = {}
    for ref in dict.fromkeys(references):
        if not re.fullmatch(r"@[a-zA-Z0-9_]+|-100[0-9]+", ref):
            raise InputError(f"Укажите @имя или числовой ID канала вместо {ref}.")
        try:
            chat = await bot.get_chat(int(ref) if ref.startswith("-") else ref)
            if chat.type != ChatType.CHANNEL:
                raise InputError(f"{ref} должен быть каналом.")
            membership = await bot.get_chat_member(chat.id, bot.id)
            if membership.status not in ADMINS:
                raise InputError(f"Назначьте бота администратором канала {ref}.")
        except TelegramError as exc:
            raise InputError(f"Не удалось проверить {ref}. Проверьте ID и права бота.") from exc
        url = f"https://t.me/{chat.username}" if chat.username else chat.invite_link
        if not url:
            raise InputError(f"Для {ref} нужна ссылка-приглашение. Дайте боту право приглашать пользователей.")
        channels[chat.id] = {"id": chat.id, "title": chat.title, "url": url}
    return list(channels.values())


class ChannelGate:
    def __init__(self, store, admin_ids):
        self.store = store
        self.admin_ids = admin_ids

    async def admin(self, update, context):
        message = update.message
        if message.chat.type != ChatType.PRIVATE or message.from_user.id not in self.admin_ids:
            await message.reply_text("Команда доступна администраторам бота.")
            return
        args = context.args
        if not args:
            summaries = ["Сейчас — проверка выключена"]
            now = datetime.now(UTC)
            for timestamp, on_start, channels in self.store.channel_rules():
                date = datetime.fromtimestamp(timestamp, UTC)
                if date <= now:
                    summaries.clear()
                    when = "Сейчас"
                else:
                    when = date.strftime("С %d.%m.%Y %H:%M UTC")
                mode = "при /start и перед запросом" if on_start else "перед запросом"
                summaries.append(f"{when} — {mode}" if channels else f"{when} — проверка выключена")
                summaries.extend(f"{c['title']} ({c['id']})" for c in channels)
            summaries.append("\n" + ADMIN_HELP)
            page = ""
            for line in summaries:
                if len(page) + len(line) + 1 > 4096:
                    await message.reply_text(page)
                    page = ""
                page = f"{page}\n{line}" if page else line
            await message.reply_text(page)
            return
        if args == ["cancel"]:
            cancelled = self.store.cancel_channel_publication()
            await message.reply_text("Публикация отменена." if cancelled else "Запланированной публикации нет.")
            return
        try:
            if len(args) < 2:
                raise InputError(ADMIN_HELP)
            when = publication_time(args[0])
            mode = args[1]
            if args[1:] == ["off"]:
                channels = []
            elif mode in {"start", "request"} and len(args) >= 3:
                channels = await resolve_channels(context.bot, args[2:])
            else:
                raise InputError(ADMIN_HELP)
            self.store.publish_channels(when, mode == "start", channels)
        except InputError as exc:
            await message.reply_text(str(exc))
            return
        await message.reply_text("Настройки применены." if when is None else f"Публикация запланирована на {args[0]} UTC.")

    async def prompt(self, bot, uid, *, at_start=False):
        missing = []
        unavailable = False
        for channel in self.store.required_channels(uid, at_start=at_start):
            try:
                member = await bot.get_chat_member(channel["id"], uid)
            except TelegramError:
                logging.warning("Не удалось проверить канал %s", channel["id"], exc_info=True)
                unavailable = True
                continue
            if member.status in ADMINS or member.status == ChatMemberStatus.MEMBER:
                continue
            if member.status == ChatMemberStatus.RESTRICTED and member.is_member:
                continue
            missing.append([InlineKeyboardButton(channel["title"], url=channel["url"])])
        if not missing and not unavailable:
            return None
        lines = []
        if missing:
            lines.append("Чтобы пользоваться ботом бесплатно, подпишитесь на каналы ниже.")
        if unavailable:
            lines.append("Telegram не подтвердил статус подписки в одном из каналов. Попробуйте ещё раз позже.")
        lines.append("Затем нажмите «Проверить подписку».")
        return "\n".join(lines), InlineKeyboardMarkup([
            *missing, [InlineKeyboardButton("Проверить подписку", callback_data=CHECK)]
        ])

    async def allow(self, message, bot, *, at_start=False):
        prompt = await self.prompt(bot, message.chat_id, at_start=at_start)
        if prompt:
            text, markup = prompt
            await message.reply_text(text, reply_markup=markup)
            return False
        return True

    async def recheck(self, update, context):
        query = update.callback_query
        message = query.message
        if not message or message.chat.type != ChatType.PRIVATE or query.from_user.id != message.chat_id:
            await query.answer()
            return
        await query.answer("Проверяю подписку…")
        prompt = await self.prompt(context.bot, message.chat_id)
        if prompt:
            text, markup = prompt
            if message.text != text or message.reply_markup != markup:
                await query.edit_message_text(text, reply_markup=markup)
            else:
                await message.reply_text("Пока не удалось подтвердить подписку на все каналы. "
                                         "Повторите проверку кнопкой выше.")
        else:
            await query.edit_message_text("Можно продолжить. Отправьте материал для обработки.")
