"""Friday Telegram publisher. Use --check for a completely offline preflight."""

import argparse
import asyncio
import logging
import os
import re
import signal
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.events import EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from friday_calendar import (GRACE, PHOTO_NAMES, Calendar, StorageError,
                             friday_trigger, inspect_state)
from dotenv import load_dotenv
from mpmath import mp
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.request import HTTPXRequest

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_TIMEZONE = "Asia/Yekaterinburg"
PHOTO_TIMEOUT = 45
NOTIFY_TIMEOUT = 15
SHUTDOWN_TIMEOUT = 90
MISFIRE_GRACE_TIME = GRACE
deerday_chance = 12
mp.dps = 61
logger = logging.getLogger(__name__)


class ConfigError(ValueError):
    """Safe diagnostic containing variable/file names, never their values."""


class SecretFormatter(logging.Formatter):
    def __init__(self, token=""):
        super().__init__("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
        self.token = token

    def format(self, record):
        # Sanitize the final output, including third-party exception tracebacks.
        output = super().format(record)
        if self.token:
            output = output.replace(self.token, "[REDACTED]")
        output = re.sub(r"https?://[^\s]+", "[REDACTED]", output)
        return re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{20,}", "[REDACTED]", output)


def configure_logging(token=""):
    handler = logging.StreamHandler()
    handler.setFormatter(SecretFormatter(token))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("httpx", "httpcore", "telegram"):
        logging.getLogger(name).setLevel(logging.ERROR)


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    channel_id: str = field(repr=False)
    admin_id: int = field(repr=False)
    timezone: ZoneInfo
    state_dir: Path


def load_config(*, use_dotenv=True):
    if use_dotenv:
        # Explicit path; process environment (including systemd) takes precedence.
        load_dotenv(BASE_DIR / ".env", override=False, interpolate=False)
    required = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID", "ADMIN_ID")
    values = {name: os.environ.get(name, "").strip() for name in required}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ConfigError("Не заданы обязательные переменные: " + ", ".join(missing))
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", values["TELEGRAM_BOT_TOKEN"]):
        raise ConfigError("Неверный формат TELEGRAM_BOT_TOKEN")
    channel = values["TELEGRAM_CHANNEL_ID"]
    if not (re.fullmatch(r"-[1-9]\d*", channel)
            or re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{4,31}", channel)):
        raise ConfigError("TELEGRAM_CHANNEL_ID: нужен отрицательный ID или @username")
    if not re.fullmatch(r"[1-9]\d*", values["ADMIN_ID"]):
        raise ConfigError("ADMIN_ID: нужен положительный числовой ID пользователя")
    timezone_name = os.environ.get("FRIDAY_TIMEZONE", DEFAULT_TIMEZONE).strip()
    try:
        timezone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("FRIDAY_TIMEZONE: нужен доступный часовой пояс IANA") from None
    default_dir = Path("/var/lib/fridayscripts")
    if os.name == "nt":
        default_dir = Path(os.environ.get("LOCALAPPDATA", BASE_DIR.anchor)) / "fridayscripts-state"
    directory = Path(os.environ.get("STATE_DIRECTORY", os.environ.get("FRIDAY_STATE_DIR", default_dir)))
    if not directory.is_absolute() or directory.resolve().is_relative_to(Path("/opt/fridayscripts").resolve()):
        raise ConfigError("FRIDAY_STATE_DIR: нужен абсолютный путь вне /opt/fridayscripts")
    if directory.exists() and not directory.is_dir():
        raise ConfigError("FRIDAY_STATE_DIR: ожидается каталог")
    return Config(values["TELEGRAM_BOT_TOKEN"], channel, int(values["ADMIN_ID"]), timezone, directory)


def validate_photos(base_dir=BASE_DIR):
    for name in PHOTO_NAMES:
        path = base_dir / name
        try:
            if not path.is_file() or path.stat().st_size == 0:
                raise OSError("missing or empty file")
            with path.open("rb") as photo:
                if not photo.read(1):
                    raise OSError("empty file")
        except OSError:
            raise ConfigError(f"Фотография отсутствует, пуста или недоступна для чтения: {name}") from None


def select_photo(now):
    # Keep the original pi digit, date arithmetic and 1/12 selection rule.
    day, month, year = now.day, now.month, now.year
    pi_modifier = int(str(mp.pi)[14:][day])
    rand_num = (day + month + year + pi_modifier) % deerday_chance
    name = "deerday.jpg" if rand_num == min(5, deerday_chance - 1) else "newfriday.jpg"
    return BASE_DIR / name


async def send_message(bot, chat_id, text, **options):
    # Intentionally propagate API failures to the caller. No automatic retries.
    return await asyncio.wait_for(
        bot.send_message(chat_id=chat_id, text=text, **options), timeout=NOTIFY_TIMEOUT
    )


async def send_photo(bot, chat_id, photo_path, caption=None):
    with photo_path.open("rb") as photo:
        if not photo.read(1):
            raise OSError("empty photo")
        photo.seek(0)
        return await asyncio.wait_for(
            bot.send_photo(chat_id=chat_id, photo=photo, caption=caption), timeout=PHOTO_TIMEOUT
        )


async def notify_admin(bot, config, text, *, context, **options):
    try:
        await send_message(bot, config.admin_id, text, **options)
        logger.info("Уведомление администратору доставлено: %s", context)
        return True
    except Exception as error:
        # Never log exception text/URL, nor send a traceback to Telegram.
        logger.error("Не удалось уведомить администратора (%s): %s; повторов нет",
                     context, type(error).__name__)
        return False


def media_source(post):
    if post.media == "auto":
        return select_photo(date.fromisoformat(post.friday))
    if post.media in PHOTO_NAMES:
        return BASE_DIR / post.media
    if post.media.startswith("file:"):
        return post.media[5:]
    if post.media:
        raise ValueError("Invalid media")
    return None


async def deliver(bot, chat_id, post):
    source = media_source(post)
    if source is None:
        return await asyncio.wait_for(bot.send_message(chat_id=chat_id, text=post.text),
                                      timeout=PHOTO_TIMEOUT)
    if isinstance(source, Path):
        return await send_photo(bot, chat_id, source, post.text or None)
    return await asyncio.wait_for(bot.send_photo(chat_id=chat_id, photo=source,
                                                 caption=post.text or None), PHOTO_TIMEOUT)


def describe(cal, post):
    label = {"regular": "Обычная пятница", "special": "Особенная пятница",
             "extra": "Дополнительный пост"}[post.kind]
    if post.friday:
        label += " за " + date.fromisoformat(post.friday).strftime("%d.%m.%Y")
    title = post.title or post.text[:60]
    zone = "ЕКБ" if cal.zone.key == DEFAULT_TIMEZONE else cal.zone.key
    return f"{cal.local(post.due):%d.%m.%Y %H:%M} {zone} — {label} {title}".strip()


def reminder_buttons(pair):
    rows = []
    for post in (pair.post, pair.other):
        ref = f"{post.id}:{post.revision}"
        rows.append([InlineKeyboardButton("Открыть публикацию", callback_data="open:"+ref),
                     InlineKeyboardButton("Изменить время", callback_data="time:"+ref)])
        if post.kind == "extra":
            rows.append([InlineKeyboardButton("Отменить дополнительный пост", callback_data="cancel:"+ref)])
    return InlineKeyboardMarkup(rows)


class Publisher:
    def __init__(self, bot, config, calendar, stop_event=None):
        self.bot = bot
        self.config = config
        self.cal = calendar
        self.stop_event = stop_event or asyncio.Event()
        self.active_tasks = set()
        self.stopping = False
        self.failure = False

    def stopped(self):
        return self.stopping or self.stop_event.is_set()

    def describe(self, post):
        return describe(self.cal, post)

    media_source = staticmethod(media_source)

    async def reply(self, text, markup):
        await send_message(self.bot, self.config.admin_id, text, reply_markup=markup)

    async def preview(self, post):
        await deliver(self.bot, self.config.admin_id, post)

    async def warn(self, text, context, **options):
        return await notify_admin(self.bot, self.config, text, context=context, **options)

    async def reminders(self):
        while not self.stopped():
            pair = self.cal.reminder()
            if not pair:
                return
            first = min(pair.post.due, pair.other.due)
            timing = "Позднее предупреждение" if first - self.cal.now() < 48*3600 else "Через двое суток"
            text = (f"⚠️ {timing}. {pair.level}\n{describe(self.cal, pair.post)}\n"
                    f"{describe(self.cal, pair.other)}\nОбе публикации разрешены.")
            success = await self.warn(text, "конфликт", reply_markup=reminder_buttons(pair))
            self.cal.notified(pair, success)

    async def publish(self, post):
        label = self.describe(post)
        if post.status != "sending":
            reason = "Пропущен срок" if post.status == "missed" else "Конфликт без подтверждения"
            await self.warn(f"{reason}. {label}", "пропуск")
            return
        try:
            result = await deliver(self.bot, self.config.channel_id, post)
            message_id = result.message_id
        except asyncio.CancelledError:
            self.cal.finish(post, "unknown", error="shutdown")
            raise
        except Exception as error:
            rejected = isinstance(error, BadRequest) or (
                isinstance(error, TelegramError) and not isinstance(error, NetworkError))
            status = "failed" if rejected else "unknown"
            self.cal.finish(post, status, error=type(error).__name__)
            reason = "Telegram отклонил публикацию" if rejected else "Результат неизвестен. Проверьте канал"
            logger.error("Публикация %s: %s", post.id, type(error).__name__)
            await self.warn(f"{reason}. {label}. Повтора нет.", "ошибка публикации")
        else:
            self.cal.finish(post, "sent", message_id)
            logger.info("Публикация %s подтверждена", post.id)
            await self.warn(f"Telegram подтвердил публикацию. {label}", "успех публикации")

    async def run_job(self):
        if self.stopped() or self.active_tasks:
            return
        task = asyncio.current_task()
        self.active_tasks.add(task)
        try:
            self.cal.extend()
            await self.reminders()
            while not self.stopped():
                post = self.cal.claim()
                if not post:
                    return
                await self.publish(post)
        except asyncio.CancelledError:
            logger.warning("Отправка отменена при остановке. Повтора нет.")
        except Exception as error:
            self.failure = self.stopping = True
            self.stop_event.set()
            logger.error("Диспетчер остановлен: %s", type(error).__name__)
            await self.warn("Отправка остановлена. Проверьте SQLite и канал.", "ошибка диспетчера")
        finally:
            self.active_tasks.discard(task)

    async def stop(self, scheduler):
        self.stopping = True
        if scheduler.running:
            scheduler.pause()
        # Let already queued coroutines observe stopping before taking the snapshot.
        await asyncio.sleep(0)
        tasks = set(self.active_tasks)
        if tasks:
            logger.info("Ожидание текущей отправки перед остановкой (до %s секунд)", SHUTDOWN_TIMEOUT)
            _, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_TIMEOUT)
            if pending:
                logger.warning("Время остановки истекло; результат отправки может быть неизвестен. Повтора нет.")
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        if scheduler.running:
            # APScheduler 3.11.0 cancels pending async jobs even with wait=True.
            # Drain them ourselves first, then wait for the shutdown callback.
            scheduler.shutdown(wait=False)
            await asyncio.sleep(0)


def scheduler_event(event):
    if event.code == EVENT_JOB_MISSED:
        logger.warning("Тик пропущен: задержка превысила %s секунд; автоматического повтора нет",
                       MISFIRE_GRACE_TIME)
    else:
        logger.warning("Тик пропущен: предыдущее задание ещё выполняется")


def create_scheduler(publisher, config):
    scheduler = AsyncIOScheduler(timezone=config.timezone)
    scheduler.add_job(publisher.run_job, "interval", seconds=15, id="friday_photo",
                      max_instances=1, coalesce=True, misfire_grace_time=MISFIRE_GRACE_TIME)
    scheduler.add_listener(scheduler_event, EVENT_JOB_MISSED | EVENT_JOB_MAX_INSTANCES)
    return scheduler


def install_signal_handlers(stop_event):
    loop = asyncio.get_running_loop()
    old_handlers = {}
    native_signals = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        old_handlers[sig] = signal.getsignal(sig)
        try:
            loop.add_signal_handler(sig, stop_event.set)
            native_signals.append(sig)
        except NotImplementedError:  # Windows development/test environment
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop_event.set))

    def restore():
        for sig in native_signals:
            loop.remove_signal_handler(sig)
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
    return restore


@contextmanager
def process_lock(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "publisher.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if lock.seek(0, os.SEEK_END) and not (directory / "calendar.sqlite3").is_file():
            raise StorageError("Потерян файл SQLite. Восстановите резервную копию")
        yield lock


async def poll(publisher):
    from friday_admin import Admin
    admin = Admin(publisher)
    offset = None
    while not publisher.stopped():
        try:
            updates = await publisher.bot.get_updates(offset=offset, timeout=10,
                                                      allowed_updates=["message", "callback_query"])
        except BadRequest:
            raise
        except NetworkError as error:
            logger.warning("Ошибка polling: %s", type(error).__name__)
            await asyncio.sleep(3)
            continue
        for update in updates:
            if publisher.stopped():
                return
            offset = update.update_id + 1
            try:
                await admin.handle(update)
            except StorageError:
                raise
            except Exception as error:
                logger.error("Ошибка обработки обновления: %s", type(error).__name__)


async def serve(bot, config, cal, stop_event):
    publisher = Publisher(bot, config, cal, stop_event)
    scheduler = create_scheduler(publisher, config)
    if not await bot.delete_webhook(drop_pending_updates=True):
        raise RuntimeError("Не удалось начать polling")
    for post in cal.recover():
        await publisher.warn("Результат неизвестен. Проверьте канал. " + describe(cal, post),
                             "восстановление")
    if stop_event.is_set():
        return
    scheduler.start()
    polling = asyncio.create_task(poll(publisher))
    stopping = asyncio.create_task(stop_event.wait())
    job = asyncio.create_task(publisher.run_job())
    try:
        next_post = cal.active()
        if next_post:
            next_run = cal.local(next_post[0].due)
            text = f"Планировщик запущен. Следующая публикация: {next_run.isoformat()} ({config.timezone.key})."
            await publisher.warn(text, "запуск планировщика")
        await asyncio.wait([polling, stopping], return_when=asyncio.FIRST_COMPLETED)
        if polling.done():
            await polling
    finally:
        publisher.stopping = True
        polling.cancel()
        stopping.cancel()
        await asyncio.gather(polling, stopping, return_exceptions=True)
        await publisher.stop(scheduler)
        await job
    if publisher.failure:
        raise StorageError("Планировщик остановлен")


async def main(config, stop_event=None):
    stop_event = stop_event if stop_event is not None else asyncio.Event()
    restore_signals = install_signal_handlers(stop_event)
    try:
        async with AsyncExitStack() as requests:
            request = HTTPXRequest(connection_pool_size=2, connect_timeout=10, read_timeout=15,
                                   write_timeout=15, media_write_timeout=20, pool_timeout=5)
            requests.push_async_callback(request.shutdown)
            updates_request = HTTPXRequest()
            requests.push_async_callback(updates_request.shutdown)
            # PTB 22.0 Bot.shutdown() returns early if initialize() failed.
            # Explicit, idempotent request cleanup covers that startup failure too.
            async with Bot(token=config.token, request=request,
                           get_updates_request=updates_request) as bot:
                if stop_event.is_set():
                    return
                with process_lock(config.state_dir) as lock:
                    cal = Calendar(config.state_dir / "calendar.sqlite3", config.timezone)
                    try:
                        if not lock.seek(0, os.SEEK_END):
                            lock.write(b"initialized")
                            lock.flush()
                            os.fsync(lock.fileno())
                        await serve(bot, config, cal, stop_event)
                    finally:
                        cal.close()
        logger.info("Планировщик и Bot остановлены")
    except Exception as error:
        if stop_event.is_set() and not isinstance(error, StorageError):
            logger.info("Остановка во время запуска или закрытия Bot")
        else:
            raise
    finally:
        restore_signals()


def cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Проверить настройки и фото без Telegram API")
    parser.add_argument("--no-dotenv", action="store_true", help="Использовать только окружение процесса")
    args = parser.parse_args(argv)
    configure_logging()
    try:
        config = load_config(use_dotenv=not args.no_dotenv)
        configure_logging(config.token)
        validate_photos()
        if args.check:
            if inspect_state(config.state_dir / "calendar.sqlite3", config.timezone):
                logger.info("SQLite проверена в режиме чтения")
            else:
                marker = config.state_dir / "publisher.lock"
                if marker.is_file() and marker.stat().st_size:
                    raise StorageError("Потерян файл SQLite. Восстановите резервную копию")
                logger.info("SQLite будет создана при первом штатном запуске")
            now = datetime.now(config.timezone)
            next_run = friday_trigger(config.timezone).get_next_fire_time(None, now)
            logger.info("Конфигурация и обе фотографии проверены. Следующая публикация: %s (%s)",
                        next_run.isoformat(), config.timezone.key)
        else:
            asyncio.run(main(config))
        return 0
    except (ConfigError, StorageError) as error:
        logger.error("%s", error)
    except KeyboardInterrupt:
        logger.info("Остановка по SIGINT")
        return 0
    except Exception as error:
        logger.error("Фатальная ошибка запуска/остановки: %s", type(error).__name__)
    return 1


if __name__ == "__main__":
    raise SystemExit(cli())
