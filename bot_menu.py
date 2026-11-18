"""Telegram reply keyboard and inline navigation for private chats."""

import time
from datetime import UTC, datetime
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from billing import FREE_VOICES, InputError
from voice import VOICES

SAMPLE_PROMPT = (
    "Запишите 5–15 секунд своим голосом или пришлите аудиофайл с чистой речью. "
    "Затем я попрошу текст для озвучки."
)

PLANS = (
    "Бесплатно — ежедневно 2 обычные озвучки и 2 расшифровки, до 30 с каждая. "
    "Три голоса, стандартная скорость.\n"
    "Кредиты — 10 за каждые начатые 90 с озвучки или субтитров, либо 60 с клонирования.\n"
    "Подписка на месяц — ежедневно по 10 мин обычной озвучки и субтитров, 5 мин клонирования.\n"
    "Платные тарифы открывают все стандартные голоса. Сутки считаются по UTC.\n"
    "Выбор тарифа: /plan free, /plan credits, /plan subscription. Тестовая покупка — /buy."
)


ROOT = (
    (("Озвучить", "speech"), ("Субтитры", "subs"), ("Создать клон голоса", "clone")),
    (("Ваш аккаунт", "account"), ("Купить кредиты/подписку", "shop"), ("О сервисе", "about")),
)
SECTIONS = dict(item for row in ROOT for item in row)
MAIN = ReplyKeyboardMarkup([[label for label, _ in row] for row in ROOT],
                           resize_keyboard=True, is_persistent=True)
PLAN_NAMES = {"free": "Бесплатный", "credits": "За кредиты", "subscription": "По подписке"}
PRODUCTS = {"credits": "100 кредитов", "month": "Подписка на месяц"}
HOME = ("Главное меню", "home")
BACK = "Назад"


class BotMenu:
    def __init__(self, store):
        self.store = store

    async def home(self, message, text="Выберите раздел."):
        self.store.use_standard_voice(message.chat_id)
        self.store.set_dialog(message.chat_id, "home", "")
        await message.reply_text(text, reply_markup=MAIN)

    async def input(self, message, screen):
        """Handle keyboard taps before treating any user text as an inference request."""
        if section := SECTIONS.get(message.text):
            await self.show(message, section)
            return True
        if screen == "clone_locked" or screen.startswith("offer."):
            await message.reply_text("Выберите действие кнопкой под сообщением или откройте главное меню.", reply_markup=MAIN)
            return True
        if screen != "promo":
            return False
        if not message.text:
            await message.reply_text("Пришлите промокод текстом или выберите другой раздел.")
            return True
        try:
            notice = self.store.redeem(message.chat_id, message.text)
        except InputError as error:
            await message.reply_text(str(error))
        else:
            await self.show(message, "account", notice=notice)
        return True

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
                self.store.select(uid, "voice", value)
                target = "speech"
            elif action.startswith("plan."):
                value = action.removeprefix("plan.")
                self.store.select(uid, "plan", value)
                target = "account"
            elif action == "confirm" and screen.startswith("offer."):
                product = screen.removeprefix("offer.")
                price = self.store.purchase(uid, f"menu:{uid}:{revision}", product)
                notice = f"Тестовая покупка выполнена. {PRODUCTS[product]} за {price} тестовых единиц."
                target = "account"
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
        account, balance = self.store.profile(uid)
        rows = []
        back = None
        if screen == "speech":
            self.store.use_standard_voice(uid)
            text = f"Голос — {account['voice']}. Пришлите текст или файл .txt в UTF-8. В ответ придёт MP3."
            rows = [[("Выбрать голос", "voices")]]
        elif screen == "voices":
            voices = FREE_VOICES if account["plan"] == "free" else VOICES
            choices = [(voice, f"voice.{voice}") for voice in voices]
            rows = [choices[i:i + 3] for i in range(0, len(choices), 3)]
            text = f"Сейчас выбран {account['voice']}. Каким голосом озвучить текст?"
            back = "speech"
        elif screen == "subs":
            self.store.use_standard_voice(uid)
            text = "Пришлите видео MP4 или MOV до 20 МБ. В ответ придёт файл SRT с таймкодами."
        elif screen == "clone":
            eligible = ((account["plan"] == "credits" and balance >= 10) or
                        (account["plan"] == "subscription" and account["until_ts"] > time.time()))
            if eligible:
                sample = None if replace_sample else account["sample"]
                self.store.mode(uid, clone=True, sample=sample)
                text = SAMPLE_PROMPT
                if sample:
                    text = "Пришлите текст или .txt для озвучки голосом из вашего образца."
                    rows = [[("Заменить образец", "replace")]]
            else:
                text = "Для озвучки своим голосом нужен кредитный тариф с балансом от 10 кредитов или активная подписка."
                rows = [[("Выбрать тариф", "tariffs"), ("Купить", "shop")]]
                screen = "clone_locked"
        elif screen == "account":
            text = (f"Ваш аккаунт\nТариф — {PLAN_NAMES[account['plan']]}\nКредиты — {balance}\n"
                    f"Голос — {account['voice']}\nСкидка на покупку — {account['discount']}%")
            if account["until_ts"]:
                until = datetime.fromtimestamp(account["until_ts"], UTC).strftime("%d.%m.%Y %H:%M UTC")
                text += f"\nПодписка до {until}"
            rows = [[("Выбрать тариф", "tariffs"), ("Ввести промокод", "promo")], [("Купить", "shop")]]
        elif screen == "tariffs":
            text = f"Текущий тариф — {PLAN_NAMES[account['plan']]}. Выберите тариф для следующих запросов."
            rows = [[(label, f"plan.{key}")] for key, label in PLAN_NAMES.items()]
            back = {"plans": "plans", "clone_locked": "clone"}.get(parent, "account")
        elif screen == "promo":
            text = "Пришлите промокод следующим сообщением."
            back = "shop" if parent == "shop" else "account"
        elif screen == "shop":
            text = "Выберите тестовую покупку. Оплата имитируется."
            rows = [[(label, f"offer.{key}")] for key, label in PRODUCTS.items()]
            rows.append([("Условия тарифов", "plans"), ("Ввести промокод", "promo")])
        elif screen.startswith("offer.") and screen.removeprefix("offer.") in PRODUCTS:
            product = screen.removeprefix("offer.")
            price = self.store.price(product, account["discount"])
            text = f"{PRODUCTS[product]} — {price} тестовых единиц. Подтвердить тестовую покупку?"
            rows = [[("Подтвердить покупку", "confirm")]]
            back = "shop"
        elif screen == "plans":
            text = PLANS
            rows = [[("Выбрать тариф", "tariffs"), ("Купить", "shop")]]
            back = parent if parent in {"shop", "about"} else None
        elif screen == "about":
            text = "Бот озвучивает тексты стандартным голосом или по вашему образцу и создаёт субтитры для видео."
            rows = [[("Условия тарифов", "plans")]]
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
