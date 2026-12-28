import asyncio
import TelegramMain as app
from test_telegram import config, fake_bot
from types import SimpleNamespace
from telegram.error import BadRequest, Forbidden, TimedOut
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from friday_calendar import Calendar, Invalid, Post, StorageError, inspect_state

ZONE = ZoneInfo("Asia/Yekaterinburg")
FRIDAY = date(2027, 1, 8)


class Fixture:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "calendar.sqlite3"
        self.clock = datetime(2026, 12, 31, 12, tzinfo=ZONE)
        self.open()

    def open(self):
        self.cal = Calendar(self.path, ZONE, lambda: self.clock)
        self.addCleanup(self.cal.close)

    def restart(self):
        self.cal.close()
        self.open()

    def special(self, day=FRIDAY, **changes):
        return replace(self.cal.slot(day), kind="special", **changes)

    def extra(self, offset=0, **changes):
        return Post(self.cal.nominal(FRIDAY) + offset, **changes)


class CalendarTests(Fixture, unittest.TestCase):
    def test_A02_A24_nearest(self):
        self.clock = datetime(2027, 1, 8, 4, 59, tzinfo=timezone.utc)
        self.assertEqual(self.cal.slot().friday, str(FRIDAY))
        self.clock += timedelta(minutes=1)
        self.assertEqual(self.cal.slot().friday, str(FRIDAY))
        self.clock += timedelta(seconds=1)
        self.assertEqual(self.cal.slot().friday, "2027-01-15")
        with self.assertRaises(StorageError):
            Calendar(self.path, ZoneInfo("UTC"))
        self.assertTrue(inspect_state(self.path, ZONE))

    def test_A03_A09_A13_A14_A21_one_slot(self):
        day = date(2028, 1, 7)
        draft = self.special(day, media="file:abc", text="Тест")
        self.assertEqual(self.cal.slot(day).kind, "regular")
        saved = self.cal.save(draft)
        self.restart()
        self.assertEqual(self.cal.slot(day), saved)
        with self.assertRaises(Invalid):
            self.cal.save(draft)
        self.assertEqual(self.cal.save(saved, "reset").kind, "regular")
        self.assertEqual(self.cal.slot(FRIDAY).revision, 0)
        late = self.cal.save(self.special(due=self.cal.nominal(FRIDAY) + 86400))
        self.clock = self.cal.local(self.cal.nominal(FRIDAY) + 1)
        with self.assertRaises(Invalid):
            self.cal.save(late, "reset")
        self.assertEqual(self.cal.save(late, "cancel").status, "cancelled")

    def test_A17_validation(self):
        with self.assertRaises(Invalid):
            self.cal.slot(date(2027, 1, 7))
        for draft in (self.extra(), self.extra(text=" "), self.extra(text="x"*4097),
                      self.extra(media="file:abc", text="😀"*513), self.extra(media="../x"),
                      self.extra(media="https://invalid"), self.extra(-86400*30, text="x")):
            with self.assertRaises(Invalid):
                self.cal.save(draft)
        self.assertEqual(len(self.cal.active()), 4)

    def test_A20_A22_first_start_and_corruption(self):
        self.assertEqual(len(self.cal.active()), 4)
        self.cal.close()
        self.path.write_bytes(b"corrupt")
        with self.assertRaises(sqlite3.DatabaseError):
            self.open()

    def test_A06_A07_A08_A11_A12_A21_conflicts(self):
        self.assertFalse(self.cal.preview(self.extra(-2*86400, text="Среда")))
        post = self.extra(text="Шарик")
        pair, = self.cal.preview(post)
        self.assertEqual(pair.level, "Совпадение времени")
        with self.assertRaises(Invalid):
            self.cal.save(post)
        saved = self.cal.save(post, approval=(pair.key,))
        self.assertIsNone(self.cal.reminder())
        self.clock = self.cal.local(post.due - 48*3600)
        self.assertEqual(self.cal.reminder().key, pair.key)
        self.restart()
        self.assertIsNone(self.cal.reminder())
        changed = replace(saved, text="День рождения")
        self.cal.save(changed, approval=(pair.key,))
        self.assertIsNone(self.cal.reminder())
        moved = replace(self.cal.get(saved.id), due=post.due+21600)
        new, = self.cal.preview(moved)
        self.assertEqual(new.level, "Тот же день")
        self.cal.save(moved, approval=(new.key,))
        self.assertEqual(self.cal.reminder().key, new.key)
        far = Post(self.cal.nominal(date(2028, 1, 7)), text="Далеко")
        self.assertEqual(self.cal.preview(far)[0].other.kind, "regular")

    def test_A10_A12_cancel_before_reminder(self):
        extra = self.extra(text="Один")
        saved = self.cal.save(extra, approval=tuple(p.key for p in self.cal.preview(extra)))
        self.cal.save(saved, "cancel")
        self.clock = self.cal.local(extra.due - 3600)
        self.assertIsNone(self.cal.reminder())

    def test_A10_A12_A16_recheck(self):
        special = self.cal.save(self.special(due=self.cal.nominal(FRIDAY)+86400))
        extra = self.cal.save(self.extra(text="Кот"))
        pair, = self.cal.preview(special, "reset")
        another = replace(self.extra(text="Два"), due=extra.due+60)
        self.cal.save(another, approval=tuple(p.key for p in self.cal.preview(another)))
        with self.assertRaises(Invalid):
            self.cal.save(special, "reset", (pair.key,))
        self.cal.save(extra, "cancel")
        self.cal.save(special, "reset", tuple(p.key for p in self.cal.preview(special, "reset")))
        self.clock = self.cal.local(extra.due - 3600)
        self.restart()
        self.assertIsNotNone(self.cal.reminder())
        self.assertIsNone(self.cal.reminder())


class DispatchTests(Fixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot = fake_bot()
        self.bot.send_message.return_value = self.bot.send_photo.return_value = SimpleNamespace(message_id=7)
        self.config = config()
        self.clock = self.cal.local(self.cal.nominal(FRIDAY)) - timedelta(days=2)
        self.cal.close()
        self.path = self.path.with_name("dispatch.sqlite3")
        self.open()

    async def tick(self):
        await app.Publisher(self.bot, self.config, self.cal).run_job()

    async def test_A06_A11_exact_reminder_and_two_sends(self):
        draft = self.extra(text="Шарик")
        self.cal.save(draft, approval=tuple(p.key for p in self.cal.preview(draft)))
        await self.tick()
        self.assertIn("Через двое суток", self.bot.send_message.call_args.kwargs["text"])
        self.assertIn("08.01.2027 10:00 ЕКБ", self.bot.send_message.call_args.kwargs["text"])
        self.restart()
        await self.tick()
        self.bot.send_message.assert_awaited_once()
        self.clock += timedelta(days=2)
        sequence = []
        async def send(**kwargs):
            if kwargs["chat_id"] == self.config.channel_id:
                sequence.append("text" if "text" in kwargs else "photo")
            return SimpleNamespace(message_id=7)
        self.bot.send_photo.side_effect = self.bot.send_message.side_effect = send
        await self.tick()
        await self.tick()
        self.assertEqual(sequence, ["text", "photo"])

    async def test_A10_unapproved_conflict(self):
        draft = self.extra(text="Шарик")
        saved = self.cal.save(draft, approval=tuple(p.key for p in self.cal.preview(draft)))
        self.cal.db.execute("DELETE FROM conflicts")
        self.clock = self.cal.local(draft.due)
        await self.tick()
        self.assertEqual(self.cal.get(saved.id).status, "failed")
        self.bot.send_photo.assert_awaited_once()
        self.assertFalse(any(c.kwargs["chat_id"] == self.config.channel_id
                             for c in self.bot.send_message.call_args_list))

    async def test_A01_regular(self):
        self.clock = self.cal.local(self.cal.nominal(FRIDAY))
        await self.tick()
        await self.tick()
        self.bot.send_photo.assert_awaited_once()
        self.assertEqual(Path(self.bot.send_photo.call_args.kwargs["photo"].name), app.select_photo(FRIDAY))
        self.assertEqual(self.bot.send_message.call_args.kwargs["chat_id"], self.config.admin_id)

    async def test_A05_A15_thursday_rejection(self):
        post = self.cal.save(self.special(due=self.cal.nominal(FRIDAY)-86400))
        self.clock = self.cal.local(post.due)
        self.bot.send_photo.side_effect = BadRequest("mock")
        await self.tick()
        self.assertEqual(self.cal.get(post.id).status, "failed")
        self.clock += timedelta(days=1)
        await self.tick()
        self.bot.send_photo.assert_awaited_once()

    async def test_A22_closed_database(self):
        self.clock = self.cal.local(self.cal.nominal(FRIDAY))
        self.cal.close()
        publisher = app.Publisher(self.bot, self.config, self.cal)
        await publisher.run_job()
        self.assertTrue(publisher.failure)
        self.bot.send_photo.assert_not_awaited()

    async def test_A16_exclusive_lock(self):
        with app.process_lock(self.path.parent):
            with self.assertRaises(OSError):
                with app.process_lock(self.path.parent):
                    self.fail("Два активных экземпляра")

    async def test_A01_A03_regular_and_override(self):
        post = self.cal.save(self.special(media="deerday.jpg"))
        self.clock = self.cal.local(post.due)
        await self.tick()
        await self.tick()
        self.bot.send_photo.assert_awaited_once()
        self.assertTrue(self.bot.send_photo.call_args.kwargs["photo"].name.endswith("deerday.jpg"))
        self.clock += timedelta(days=7)
        await self.tick()
        self.assertEqual(self.bot.send_photo.await_count, 2)
        self.assertEqual(Path(self.bot.send_photo.call_args.kwargs["photo"].name),
                         app.select_photo(self.clock.date()))
        self.assertEqual(self.cal.db.execute("SELECT message_id FROM posts WHERE id=?",
                                             (post.id,)).fetchone()[0], 7)

    async def test_A04_A05_A14_early_and_late(self):
        day = date(2027, 1, 1)
        self.clock = datetime(2026, 12, 31, 12, tzinfo=ZONE)
        # A fresh installation for the New Year slot.
        self.cal.close()
        self.path = self.path.with_name("new.sqlite3")
        self.open()
        early = self.cal.save(self.special(day, due=self.cal.nominal(day)-8*3600, text="С Новым годом"))
        late = self.cal.save(self.special(due=self.cal.nominal(FRIDAY)+86400))
        self.clock = self.cal.local(early.due)
        await self.tick()
        self.assertEqual(self.bot.send_photo.call_args.kwargs["caption"], early.text)
        self.restart()
        self.assertEqual(self.cal.slot(day).status, "sent")
        self.clock = self.cal.local(late.due-86400)
        await self.tick()
        self.bot.send_photo.assert_awaited_once()
        self.clock += timedelta(days=1)
        await self.tick()
        self.assertEqual(self.bot.send_photo.await_count, 2)
        self.assertEqual(Path(self.bot.send_photo.call_args.kwargs["photo"].name), app.select_photo(FRIDAY))

    async def test_A06_A07_A11_A19_A23_both(self):
        for post in (self.extra(text="Шарик"), self.extra(21600, media="file:xyz")):
            self.cal.save(post, approval=tuple(p.key for p in self.cal.preview(post)))
        self.bot.send_message.side_effect = Forbidden("mock")
        await self.tick()
        self.assertEqual(self.bot.send_message.await_count, 3)
        self.restart()
        await self.tick()
        self.assertEqual(self.bot.send_message.await_count, 3)
        self.bot.send_message.side_effect = None
        self.clock += timedelta(days=2)
        await self.tick()
        self.assertEqual(self.bot.send_message.call_args_list[3].kwargs["text"], "Шарик")
        self.bot.send_photo.assert_awaited_once()
        self.clock += timedelta(hours=6)
        await self.tick()
        self.assertEqual(self.bot.send_photo.call_args.kwargs["photo"], "xyz")

    async def test_A15_A16_A22_crash(self):
        post = self.cal.save(self.special())
        self.clock = self.cal.local(post.due)
        with patch.object(self.cal, "finish", side_effect=StorageError()):
            await self.tick()
        self.restart()
        self.assertEqual(self.cal.recover()[0].status, "unknown")
        await self.tick()
        self.bot.send_photo.assert_awaited_once()

    async def test_A15_A16_timeout(self):
        post = self.cal.save(self.special())
        self.clock = self.cal.local(post.due)
        self.bot.send_photo.side_effect = TimedOut()
        await asyncio.gather(self.tick(), self.tick())
        self.assertEqual(self.cal.get(post.id).status, "unknown")
        self.bot.send_photo.assert_awaited_once()

    async def test_A20_grace(self):
        post = self.cal.save(self.extra(-86400, text="Поздно"))
        self.clock = self.cal.local(self.cal.nominal(FRIDAY)+300)
        self.restart()
        await self.tick()
        self.assertEqual(self.cal.get(post.id).status, "missed")
        self.bot.send_photo.assert_awaited_once()
