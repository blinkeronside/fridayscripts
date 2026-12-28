"""One private administrator, one in-memory draft, serialized by the polling loop."""
import secrets
from dataclasses import replace
from datetime import date, datetime

from telegram.error import TelegramError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from friday_calendar import Invalid, Post, StorageError, WEEK, local_time

NEAREST = "🖼 Ближайшая пятница"
LIST = "📅 Отложенные посты"
SPECIAL = "✨ Особенная пятница"
EXTRA = "➕ Создать отложенный пост"
MENU = ReplyKeyboardMarkup([[NEAREST, LIST], [SPECIAL, EXTRA]],
                           resize_keyboard=True, is_persistent=True)
STATUS = {"scheduled": "Запланировано", "sending": "Отправляется", "sent": "Опубликовано",
          "failed": "Ошибка", "unknown": "Результат неизвестен", "missed": "Срок пропущен",
          "cancelled": "Отменено"}


def button(label, action, post=None):
    if post:
        action += f":{post.id}:{post.revision}"
    return InlineKeyboardButton(label, callback_data=action)


def ref(post):
    return f"{post.id}:{post.revision}"


class Admin:
    def __init__(self, publisher):
        self.publisher = publisher
        self.cal = publisher.cal
        self.user = publisher.config.admin_id
        self.zone = "ЕКБ" if self.cal.zone.key == "Asia/Yekaterinburg" else self.cal.zone.key
        self.clear()

    def clear(self):
        self.draft = None
        self.step = ""
        self.commands = {}
        self.approval = ()
        self.action = "save"
        self.history = []

    async def show(self, text, rows=None):
        markup = InlineKeyboardMarkup(rows) if rows else MENU
        await self.publisher.reply(text, markup)

    async def handle(self, update):
        user, chat = update.effective_user, update.effective_chat
        query = update.callback_query
        allowed = (user and chat and chat.type == "private"
                   and chat.id == user.id == self.user and not self.publisher.stopped())
        if query:
            await query.answer(None if allowed else "Доступ закрыт")
        if not allowed:
            return
        try:
            if query:
                await self.callback(query.data or "")
            elif update.message:
                await self.input(update.message)
        except Invalid as exc:
            await self.show(str(exc))
        except (StorageError, OSError):
            self.publisher.failure = True
            self.publisher.stop_event.set()
            await self.show("Планировщик остановлен. Проверьте хранилище и фотографии.")

    async def input(self, message):
        text = message.text or ""
        if text in ("/start", "/menu", "/cancel", "Отмена", NEAREST, LIST, SPECIAL, EXTRA):
            if self.draft or self.step:
                await self.show("Несохранённый черновик отменён.")
            self.clear()
            if text == NEAREST:
                return await self.card(self.cal.slot())
            if text == LIST:
                return await self.list_posts(0)
            if text == SPECIAL:
                return await self.choose()
            if text == EXTRA:
                self.draft = Post(0)
                return await self.prompt("time")
            next_post = self.cal.slot()
            await self.show(f"Панель пятниц\nРасписание активно\n{self.publisher.describe(next_post)}")
        elif text == "Назад":
            await self.back()
        elif self.step == "day" and text:
            day = self.parse(text, "%d.%m.%Y").date()
            await self.card(self.cal.slot(day))
        elif self.step == "time" and text:
            moment = self.parse(text, "%d.%m.%Y %H:%M")
            due = int(local_time(moment.date(), moment.time(), self.cal.zone).timestamp())
            if due <= self.cal.now():
                raise Invalid("Укажите будущее время")
            await self.update(due=due)
        elif self.step == "text" and text and not text.startswith("/"):
            await self.update(text=text)
        elif self.step in ("text", "photo") and message.photo:
            media = "file:" + message.photo[-1].file_id
            await self.update(media=media, text=message.caption or self.draft.text)
        else:
            await self.show("Используйте кнопки или /menu. Для отмены отправьте /cancel.")

    @staticmethod
    def parse(value, fmt):
        try:
            result = datetime.strptime(value, fmt)
            if result.strftime(fmt) == value:
                return result
        except ValueError:
            pass
        raise Invalid("Проверьте дату и формат ввода")

    async def choose(self):
        self.clear()
        self.step = "day"
        first = date.fromisoformat(self.cal.slot().friday)
        rows = []
        for index in range(4):
            day = first + index * WEEK
            post = self.cal.slot(day)
            label = day.strftime("%d.%m.%Y")
            if post.kind == "special":
                label += " · Открыть замену"
            rows.append([button(label, "open", post)])
        rows.append([button("Назад", "nearest"), button("Отмена", "menu")])
        await self.show("Выберите пятницу или введите ДД.ММ.ГГГГ", rows)

    async def list_posts(self, page):
        self.clear()
        posts = [p for p in self.cal.active() if p.kind != "regular" and p.due > self.cal.now()]
        rows = []
        for post in posts[page*6:page*6+6]:
            label = self.publisher.describe(post)
            if self.cal.pairs(post):
                label = "⚠️ " + label
            rows.append([button(label + " · Запланировано", "open", post)])
        nav = []
        if page:
            nav.append(button("Назад", f"page:{page-1}"))
        if len(posts) > (page+1)*6:
            nav.append(button("Далее", f"page:{page+1}"))
        if nav:
            rows.append(nav)
        rows.append([button(SPECIAL, "choose"), button(EXTRA, "extra")])
        await self.show("Отложенные посты" if posts else "Отложенных публикаций нет", rows)

    async def preview(self, post):
        try:
            await self.publisher.preview(post)
        except TelegramError:
            raise Invalid("Предпросмотр недоступен. Проверьте фото и повторите действие") from None

    async def card(self, post):
        self.clear()
        status = STATUS[post.status]
        if post.status == "sent" and post.friday and post.due < self.cal.nominal(date.fromisoformat(post.friday)):
            status = "Уже опубликовано досрочно"
        source = self.publisher.media_source(post)
        photo = "Фото из Telegram" if isinstance(source, str) else source.name if source else "Без фото"
        if post.media == "auto":
            photo += " · автоматический выбор"
        rows = [[button("👁 Предпросмотр", "preview", post)]]
        if post.status == "scheduled":
            rows += [[button("🔄 Заменить фото", "photo", post), button("✏️ Изменить текст", "text", post)],
                     [button("🕒 Изменить время", "time", post)]]
            if post.kind != "regular":
                rows.append([button("Отменить публикацию", "cancel", post)])
            if post.kind == "special":
                rows.append([button("↩️ Сбросить изменения", "reset", post)])
        if post.friday:
            rows.append([button("📅 Выбрать другую пятницу", "choose")])
        rows.append([button("Назад", "page:0")])
        if post.status == "scheduled" and self.cal.pairs(post):
            status += " · ⚠️ Конфликт"
        await self.show(f"{self.publisher.describe(post)}\n{status}\n{photo}", rows)
        await self.preview(post)

    async def callback(self, data):
        if data == "choose":
            return await self.choose()
        if data == "nearest":
            return await self.card(self.cal.slot())
        if data == "menu":
            self.clear()
            return await self.show("Черновик отменён")
        if data == "extra":
            self.clear()
            self.draft = Post(0)
            return await self.prompt("time")
        if data.startswith("page:") and data[5:].isdigit():
            return await self.list_posts(int(data[5:]))
        parts = data.split(":")
        if len(parts) == 5 and parts[0] == "draft":
            if self.draft and data in self.commands:
                return await self.draft_action(self.commands[data])
            raise Invalid("Черновик устарел. Откройте меню заново")
        if len(parts) != 3 or not all(p.isdigit() for p in parts[1:]):
            raise Invalid("Кнопка устарела")
        action, identity, revision = parts
        post = self.cal.get(int(identity))
        if post.revision != int(revision) or post.status != "scheduled" or action == "open":
            if action != "open":
                await self.show("Карточка обновлена")
            return await self.card(post)
        if action == "preview":
            return await self.preview(post)
        self.clear()
        self.draft = replace(post, kind="special") if post.friday else post
        if action in ("cancel", "reset"):
            self.action = action
            return await self.confirm()
        if action in ("time", "photo", "text"):
            return await self.prompt(action)
        raise Invalid("Неизвестная команда")

    def options(self, rows):
        self.commands = {}
        nonce = secrets.token_hex(6)
        keyboard = []
        for row in rows + [[("Назад", "back"), ("Отмена", "menu")]]:
            buttons = []
            for label, action in row:
                key = f"draft:{nonce}:{ref(self.draft)}:{len(self.commands)}"
                self.commands[key] = action
                buttons.append(button(label, key))
            keyboard.append(buttons)
        return keyboard

    async def prompt(self, step):
        self.step = step
        rows = []
        text = {"time": f"Введите ДД.ММ.ГГГГ ЧЧ:ММ ({self.zone})",
                "text": "Введите текст или подпись", "photo": "Пришлите фото или выберите вариант"}[step]
        if step == "photo":
            rows = [[("Свинятница", "newfriday.jpg"), ("Лосятница", "deerday.jpg")]]
            rows.append([("Автоматически", "auto")] if self.draft.friday else [("Без фото", "")])
        if step == "text":
            rows = [[("Без текста", "empty")]] if self.draft.media else [[("Добавить фото", "photo")]]
        await self.show(text, self.options(rows))

    async def update(self, **changes):
        previous = self.draft
        draft = replace(previous, **changes)
        if draft.media or draft.text:
            draft.validate(self.cal.now())
        self.history.append((previous, self.step))
        self.draft = draft
        if not draft.media and not draft.text:
            return await self.prompt("text")
        await self.confirm()

    async def confirm(self):
        self.commands = {}
        self.step = "confirm"
        pairs = self.cal.preview(self.draft, self.action)
        self.approval = tuple(pair.key for pair in pairs)
        text = self.publisher.describe(self.draft)
        if self.action == "save":
            await self.preview(self.draft)
            if self.draft.friday:
                text += "\nОбычной пятницы за " + date.fromisoformat(self.draft.friday).strftime("%d.%m.%Y") + " отдельно не будет."
        elif self.draft.friday and self.cal.nominal(date.fromisoformat(self.draft.friday)) > self.cal.now():
            text += "\nВосстановить обычную пятницу?"
            await self.preview(Post(self.cal.nominal(date.fromisoformat(self.draft.friday)),
                                    kind="regular", friday=self.draft.friday, media="auto"))
        else:
            text += "\nОтменить публикацию? Пропущенный срок не восстанавливается."
        for pair in pairs:
            text += f"\n⚠️ {pair.level}\n{self.publisher.describe(pair.post)}\n{self.publisher.describe(pair.other)}"
        label = "Выпустить обе" if pairs else "Сохранить" if self.action == "save" else "Подтвердить"
        rows = [[(label, "commit")]]
        if self.action == "save":
            rows.append([("Изменить время", "time"), ("Фото", "photo"), ("Текст", "text")])
        if len(text) > 4000:
            for start in range(0, len(text), 3900):
                await self.show(text[start:start+3900])
            text = "Подтвердите решение по всем публикациям"
        await self.show(text, self.options(rows))

    async def back(self):
        if (self.step in ("photo", "text", "time") and self.history and self.draft
                and self.draft.due > self.cal.now() and (self.draft.media or self.draft.text)):
            return await self.confirm()
        if self.history:
            self.draft, step = self.history.pop()
            await self.prompt(step)
        elif self.draft and self.draft.id:
            await self.card(self.cal.get(self.draft.id))
        else:
            self.clear()
            await self.show("Панель пятниц")

    async def draft_action(self, action):
        if action == "commit":
            if self.action == "save" and self.draft.due <= self.cal.now():
                await self.show("Срок прошёл. Выберите новое время")
                return await self.prompt("time")
            try:
                saved = self.cal.save(self.draft, self.action, self.approval)
            except Invalid:
                if self.draft.id:
                    current = self.cal.get(self.draft.id)
                    if current.revision != self.draft.revision or current.status != "scheduled":
                        await self.show("Карточка устарела")
                        return await self.card(current)
                await self.show("Проверьте изменения перед сохранением")
                return await self.confirm()
            self.clear()
            await self.publisher.reminders()
            await self.show(f"{STATUS[saved.status]}\n{self.publisher.describe(saved)}")
        elif action == "back":
            await self.back()
        elif action == "menu":
            self.clear()
            await self.show("Черновик отменён")
        elif action in ("photo", "text", "time"):
            await self.prompt(action)
        elif action == "empty":
            await self.update(text="")
        else:
            await self.update(media=action)
