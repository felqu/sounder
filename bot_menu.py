"""Telegram reply keyboard and inline navigation for private chats."""

from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from billing import InputError

SAMPLE_PROMPT = (
    "Запишите 5–15 секунд своим голосом или пришлите аудиофайл с чистой речью. "
    "Затем я попрошу текст для озвучки."
)

ROOT = (
    (("Озвучить", "speech"), ("Субтитры", "subs"), ("Создать клон голоса", "clone")),
    (("Ваш аккаунт", "account"), ("О сервисе", "about")),
)
SECTIONS = dict(item for row in ROOT for item in row)
SERVICES = {"speech": "Озвучка", "subtitles": "Субтитры", "clone": "Клонирование"}
SCREEN_SERVICES = {"speech": "speech", "subs": "subtitles", "clone": "clone"}
HOME = ("Главное меню", "home")
BACK = "Назад"


class BotMenu:
    def __init__(self, store):
        self.store = store
        rows = [[label for label, screen in row if self.available(screen)] for row in ROOT]
        self.keyboard = ReplyKeyboardMarkup([row for row in rows if row], resize_keyboard=True, is_persistent=True)

    def available(self, screen):
        service = SCREEN_SERVICES.get(screen)
        return service is None or self.store.limits[service].per_day > 0

    def limits_text(self, uid):
        remaining = self.store.remaining_today(uid)
        lines = ["Бесплатные лимиты до 00:00 UTC"]
        for service, label in SERVICES.items():
            limit = self.store.limits[service]
            if limit.per_day:
                lines.append(f"{label} — осталось {remaining[service]} из {limit.per_day}, до {limit.seconds} с за запрос.")
            else:
                lines.append(f"{label} — временно недоступно.")
        return "\n".join(lines)

    async def home(self, message, text="Выберите раздел."):
        self.store.use_standard_voice(message.chat_id)
        self.store.set_dialog(message.chat_id, "home", "")
        await message.reply_text(text, reply_markup=self.keyboard)

    async def input(self, message, screen):
        """Handle keyboard taps before treating any user text as an inference request."""
        if section := SECTIONS.get(message.text):
            await self.show(message, section)
            return True
        # Old reply keyboards and saved purchase/promo screens can outlive a deployment.
        active = {"home", "speech", "subs", "clone", "voices", "limits", "account", "about"}
        if message.text == "Купить кредиты/подписку" or screen not in active or not self.available(screen):
            await self.home(message, "Выберите услугу в обновлённом меню. Бесплатные лимиты — /limits.")
            return True
        return False

    async def callback(self, update, context):
        query = update.callback_query
        message = query.message
        if message is None or message.chat.type != "private" or query.from_user.id != message.chat_id:
            await query.answer()
            return
        _, revision, action = query.data.split(":", 2)
        screen, current = self.store.dialog(message.chat_id)
        if current != revision:
            await query.answer("Это меню устарело. Откройте нужный раздел на клавиатуре.")
            return
        await query.answer()
        uid = message.chat_id
        notice = ""
        target = action
        try:
            if action.startswith("voice."):
                value = action.removeprefix("voice.")
                self.store.select_voice(uid, value)
                target = "speech"
            elif action == "home":
                await self.home(message)
                await query.edit_message_reply_markup(reply_markup=None)
                return
            elif action == "replace":
                target = "clone"
        except InputError as error:
            target, notice = screen, str(error)
        await self.show(message, target, edit=query, notice=notice, replace_sample=action == "replace", parent=screen)

    async def show(self, message, screen, *, edit=None, notice="", replace_sample=False, parent=None):
        uid = message.chat_id
        account = self.store.profile(uid)
        rows = []
        back = None
        if not self.available(screen):
            self.store.use_standard_voice(uid)
            text = "Услуга сейчас недоступна. Выберите другой раздел."
            screen = "unavailable"
            rows = [[("Бесплатные лимиты", "limits")]]
        elif screen == "speech":
            self.store.use_standard_voice(uid)
            text = f"Голос — {account['voice']}. Пришлите текст или файл .txt в UTF-8. В ответ придёт MP3."
            rows = [[("Выбрать голос", "voices")]]
        elif screen == "voices":
            choices = [(voice, f"voice.{voice}") for voice in self.store.voices]
            rows = [choices[i:i + 3] for i in range(0, len(choices), 3)]
            text = f"Сейчас выбран {account['voice']}. Каким голосом озвучить текст?"
            back = "speech"
        elif screen == "subs":
            self.store.use_standard_voice(uid)
            text = "Пришлите видео MP4 или MOV до 20 МБ. В ответ придёт файл SRT с таймкодами."
        elif screen == "clone":
            sample = None if replace_sample else account["sample"]
            self.store.mode(uid, clone=True, sample=sample)
            text = SAMPLE_PROMPT
            if sample:
                text = "Пришлите текст или .txt для озвучки голосом из вашего образца."
                rows = [[("Заменить образец", "replace")]]
        elif screen in {"account", "limits"}:
            text = self.limits_text(uid)
            if screen == "account":
                text = f"Ваш аккаунт\nГолос — {account['voice']}\n\n{text}"
            elif parent == "about":
                back = "about"
        elif screen == "about":
            text = "Бот озвучивает тексты и создаёт субтитры для видео."
            rows = [[("Бесплатные лимиты", "limits")]]
        else:
            await self.home(message)
            return

        rows.append(([(BACK, back)] if back else []) + [HOME])
        revision = uuid4().hex[:16]
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(label, callback_data=f"nav:{revision}:{action}") for label, action in row]
            for row in rows
        ])
        if notice:
            text = f"{notice}\n\n{text}"
        if edit:
            await edit.edit_message_text(text, reply_markup=markup)
        else:
            await message.reply_text(text, reply_markup=markup)
        self.store.set_dialog(uid, screen, revision)
