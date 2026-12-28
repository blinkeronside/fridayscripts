import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import TelegramMain as app
from friday_admin import Admin, EXTRA, LIST, NEAREST, SPECIAL
from test_calendar import Fixture, FRIDAY
from test_telegram import config, fake_bot


class AdminTests(Fixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot = fake_bot()
        self.publisher = app.Publisher(self.bot, config(), self.cal)
        self.admin = Admin(self.publisher)
        self.uid = self.admin.user

    async def send(self, text="", photo=None, callback=None, uid=None, chat="private"):
        query = SimpleNamespace(data=callback, answer=AsyncMock()) if callback else None
        update = SimpleNamespace(effective_user=SimpleNamespace(id=uid or self.uid),
                                 effective_chat=SimpleNamespace(id=self.uid, type=chat),
                                 callback_query=query,
                                 message=SimpleNamespace(text=text, photo=photo, caption=None))
        await self.admin.handle(update)
        if query:
            query.answer.assert_awaited_once()

    def key(self, label):
        markup = next(c.kwargs["reply_markup"] for c in reversed(self.bot.send_message.call_args_list)
                      if "reply_markup" in c.kwargs)
        return next(b.callback_data for row in markup.inline_keyboard for b in row if b.text == label)

    async def press(self, label):
        await self.send(callback=self.key(label))

    async def test_A02_A03_A13_special(self):
        await self.send("/start")
        self.assertTrue(self.bot.send_message.call_args.kwargs["reply_markup"].is_persistent)
        await self.send(NEAREST)
        self.assertEqual(self.bot.send_photo.call_args.kwargs["chat_id"], self.uid)
        await self.send(SPECIAL)
        await self.send("08.01.2027")
        await self.press("🔄 Заменить фото")
        await self.press("Лосятница")
        await self.press("Отмена")
        self.assertEqual(self.cal.slot(FRIDAY).kind, "regular")
        await self.send(SPECIAL)
        await self.send("08.01.2027")
        await self.press("🔄 Заменить фото")
        await self.send(photo=[SimpleNamespace(file_id="xyz", file_unique_id="unused")])
        self.assertEqual(self.bot.send_photo.call_args.kwargs["photo"], "xyz")
        await self.press("Сохранить")
        self.assertEqual(self.cal.slot(FRIDAY).media, "file:xyz")
        await self.send(LIST)
        await self.send(callback=self.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data)
        await self.press("↩️ Сбросить изменения")
        await self.press("Подтвердить")
        self.assertEqual(self.cal.slot(FRIDAY).kind, "regular")

    async def test_A06_A16_A17_A23_extra(self):
        await self.send(EXTRA)
        await self.send("31.02.2027 10:00")
        await self.send("08.01.2027 10:00")
        await self.send("Шарик")
        key = self.key("Выпустить обе")
        await self.send(callback=key, uid=123)
        await self.send(callback=key, chat="group")
        self.assertEqual(len(self.cal.active()), 4)
        await self.send(callback=key)
        await self.send(callback=key)
        self.assertEqual(len(self.cal.active()), 5)
        for call in self.bot.send_message.call_args_list:
            self.assertEqual(call.kwargs["chat_id"], self.uid)
        self.bot.send_photo.assert_not_awaited()
        await self.send(LIST)
        original = self.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
        await self.send(callback=original.callback_data)
        await self.press("Отменить публикацию")
        await self.press("Подтвердить")
        self.assertEqual(len(self.cal.active()), 4)
        await self.send(callback=original.callback_data)
        self.assertIn("Отменено", self.bot.send_message.call_args_list[-2].kwargs["text"])

    async def test_A11_A23_late_photo_and_buttons(self):
        self.clock = self.cal.local(self.cal.nominal(FRIDAY)-3600)
        await self.send(EXTRA)
        await self.send("08.01.2027 10:00")
        await self.send(photo=[SimpleNamespace(file_id="photo_id")])
        self.assertEqual(self.bot.send_photo.call_args.kwargs["photo"], "photo_id")
        self.assertEqual(self.bot.send_photo.call_args.kwargs["chat_id"], self.uid)
        await self.press("Выпустить обе")
        reminder = self.bot.send_message.call_args_list[-2].kwargs
        self.assertIn("Позднее", reminder["text"])
        cancel = reminder["reply_markup"].inline_keyboard[-1][0].callback_data
        await self.send(callback=cancel)
        await self.press("Подтвердить")
        await self.send(callback=cancel)
        self.assertEqual(self.cal.slot(FRIDAY).kind, "regular")
        self.assertNotIn("extra", [p.kind for p in self.cal.active()])

    async def test_A17_expired_confirmation(self):
        await self.send(EXTRA)
        await self.send("07.01.2027 10:00")
        await self.send("Текст")
        self.clock = self.cal.local(self.cal.nominal(FRIDAY))
        await self.press("Сохранить")
        self.assertEqual(self.admin.step, "time")
        self.assertNotIn("extra", [p.kind for p in self.cal.active()])

    async def test_A17_unauthorized(self):
        await self.send("/start", uid=123)
        await self.send(NEAREST, chat="group")
        await self.send(EXTRA, uid=123)
        self.bot.send_message.assert_not_awaited()
        self.bot.send_photo.assert_not_awaited()

    async def test_A19_stop_polling(self):
        started = asyncio.Event()
        async def receive(**kwargs):
            started.set()
            await asyncio.Event().wait()

        self.bot.get_updates = AsyncMock(side_effect=receive)
        self.bot.delete_webhook = AsyncMock(return_value=True)
        task = asyncio.create_task(app.serve(self.bot, config(), self.cal, self.publisher.stop_event))
        await asyncio.wait_for(started.wait(), 2)
        self.publisher.stop_event.set()
        await asyncio.wait_for(task, 2)
        self.bot.get_updates.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()
