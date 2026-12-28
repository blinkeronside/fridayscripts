"""Friday calendar and durable publication queue. Times in SQLite are UTC seconds."""
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from apscheduler.triggers.cron import CronTrigger

PHOTO_NAMES = ("deerday.jpg", "newfriday.jpg")
FRIDAY_TIME = time(10)
WEEK = timedelta(days=7)
GRACE = 300
SCHEMA = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE posts(
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, friday TEXT UNIQUE,
    due INTEGER NOT NULL, media TEXT NOT NULL, text TEXT NOT NULL, title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled', revision INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, updated INTEGER NOT NULL,
    attempted INTEGER, sent INTEGER, message_id INTEGER, error TEXT,
    CHECK ((kind='extra' AND friday IS NULL) OR
           (kind IN ('regular','special') AND friday IS NOT NULL)),
    CHECK (status IN ('scheduled','sending','sent','failed','unknown','missed','cancelled'))
);
CREATE INDEX queue ON posts(status,due);
CREATE TABLE conflicts(key TEXT PRIMARY KEY, attempted INTEGER, delivered INTEGER);
PRAGMA user_version=1;
"""


class Invalid(ValueError):
    pass


class StorageError(RuntimeError):
    pass


def friday_trigger(zone):
    return CronTrigger(day_of_week="fri", hour=FRIDAY_TIME.hour,
                       minute=FRIDAY_TIME.minute, timezone=zone)


def stamp(moment):
    if moment.tzinfo is None:
        raise Invalid("Укажите часовой пояс")
    return int(moment.timestamp())


def local_time(day, clock, zone):
    moment = datetime.combine(day, clock, zone)
    if (moment.astimezone(timezone.utc).astimezone(zone) != moment
            or moment.replace(fold=1).utcoffset() != moment.utcoffset()):
        raise Invalid("Время неоднозначно или отсутствует в этой зоне")
    return moment


@dataclass(frozen=True)
class Post:
    due: int
    kind: str = "extra"
    friday: str | None = None
    media: str = ""
    text: str = ""
    title: str = ""
    id: int = 0
    revision: int = 0
    generation: int = 0
    status: str = "scheduled"

    def validate(self, now):
        if self.due <= now or self.due % 60:
            raise Invalid("Укажите будущую дату с точностью до минуты")
        if self.kind == "extra":
            if self.friday is not None:
                raise Invalid("Дополнительный пост независим от пятницы")
        elif self.kind != "special" or not self.friday or not self.media:
            raise Invalid("Для пятницы нужны дата и фото")
        if self.media not in ("", "auto", *PHOTO_NAMES):
            if not re.fullmatch(r"file:[A-Za-z0-9_-]{1,512}", self.media):
                raise Invalid("Пришлите фото в личный чат")
        if self.media == "auto" and not self.friday:
            raise Invalid("Автовыбор доступен для пятницы")
        if not self.media and not self.text.strip():
            raise Invalid("Добавьте текст или фото")
        limit = 1024 if self.media else 4096
        if len(self.text.encode("utf-16-le")) > limit * 2:
            raise Invalid(f"Максимум {limit} символов с учётом эмодзи")
        if len(self.title) > 80:
            raise Invalid("Название до 80 символов")


FIELDS = "due,kind,friday,media,text,title,id,revision,generation,status"


def check_schema(db, zone):
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise StorageError("Повреждена SQLite")
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise StorageError("Несовместимая версия SQLite")
    meta = dict(db.execute("SELECT key,value FROM metadata"))
    if meta.get("timezone") != zone.key:
        raise StorageError("Смена FRIDAY_TIMEZONE требует миграции расписания")
    if not {"activated", "through"} <= meta.keys():
        raise StorageError("Отсутствуют границы календаря")
    db.execute(f"SELECT {FIELDS},created,updated,attempted,sent,message_id,error FROM posts LIMIT 0")
    db.execute("SELECT key,attempted,delivered FROM conflicts LIMIT 0")


def inspect_state(path, zone):
    try:
        path.stat()
    except FileNotFoundError:
        return False
    if any(Path(str(path) + suffix).exists() for suffix in ("-journal", "-wal", "-shm")):
        raise StorageError("Для восстановления журнала нужен штатный запуск")
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        check_schema(db, zone)
    finally:
        db.close()
    return True


class Calendar:
    def __init__(self, path, zone, clock=None):
        self.zone = zone
        self.clock = clock or (lambda: datetime.now(zone))
        self.failed = False
        self.path = path
        fresh = not path.exists()
        if fresh and any(Path(str(path) + suffix).exists() for suffix in ("-journal", "-wal", "-shm")):
            raise StorageError("SQLite отсутствует, найдены служебные файлы")
        if fresh:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        self.db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3, isolation_level=None)
        try:
            if self.db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise StorageError("Нужен режим SQLite DELETE")
            self.db.execute("PRAGMA synchronous=FULL")
            if fresh:
                self.db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                now = self.now()
                first = self.next_day(now)
                self.db.executemany("INSERT INTO metadata VALUES (?,?)", [
                    ("timezone", zone.key), ("activated", str(now)),
                    ("through", str(first - WEEK))])
                self._extend(now)
                self.db.commit()
            check_schema(self.db, zone)
            self.file_info = path.stat()
            self.extend()
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def now(self):
        return stamp(self.clock())

    def local(self, instant):
        return datetime.fromtimestamp(instant, self.zone)

    def nominal(self, day):
        if day.weekday() != 4:
            raise Invalid("Выберите пятницу")
        return stamp(local_time(day, FRIDAY_TIME, self.zone))

    def next_day(self, now):
        today = self.local(now).date()
        day = today + timedelta(days=(4 - today.weekday()) % 7)
        if self.nominal(day) < now:
            day += WEEK
        return day

    @contextmanager
    def transaction(self):
        if self.failed:
            raise StorageError("Хранилище остановлено")
        try:
            if not os.path.samestat(self.path.stat(), self.file_info):
                raise StorageError("Файл SQLite заменён")
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
        except (sqlite3.Error, OSError, StorageError) as exc:
            self.failed = True
            raise StorageError("Ошибка SQLite. Отправка остановлена") from exc

    def _slot(self, day, now):
        due = self.nominal(day)
        self.db.execute("""INSERT INTO posts(kind,friday,due,media,text,title,created,updated)
            VALUES ('regular',?,?,'auto','','',?,?) ON CONFLICT(friday) DO NOTHING""",
            (str(day), due, now, now))
        return Post(*self.db.execute(f"SELECT {FIELDS} FROM posts WHERE friday=?", (str(day),)).fetchone())

    def _extend(self, now):
        through = date.fromisoformat(self.db.execute(
            "SELECT value FROM metadata WHERE key='through'").fetchone()[0])
        last = self.next_day(now) + 3 * WEEK
        while through < last:
            through += WEEK
            self._slot(through, now)
        self.db.execute("UPDATE metadata SET value=? WHERE key='through'", (str(through),))

    def extend(self):
        with self.transaction():
            self._extend(self.now())

    def slot(self, day=None):
        with self.transaction():
            now = self.now()
            if day is None:
                day = self.next_day(now)
            elif self.nominal(day) < now:
                raise Invalid("Выберите будущую пятницу")
            post = self._slot(day, now)
            if self.nominal(day) == now and post.status != "scheduled":
                return self._slot(day + WEEK, now)
            return post

    def get(self, identity):
        row = self.db.execute(f"SELECT {FIELDS} FROM posts WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise Invalid("Публикация не найдена")
        return Post(*row)

    def active(self):
        return [Post(*row) for row in self.db.execute(
            f"SELECT {FIELDS} FROM posts WHERE status='scheduled' ORDER BY due,kind DESC,id")]

    def _prepare(self, draft, action, now):
        old = self.get(draft.id) if draft.id else None
        if old and (old.status != "scheduled" or old.revision != draft.revision
                    or draft.friday != old.friday):
            raise Invalid("Карточка устарела. Откройте публикацию заново")
        if action in ("cancel", "reset"):
            if not old or old.kind == "regular":
                raise Invalid("Нечего отменять")
            if old.friday:
                due = self.nominal(date.fromisoformat(old.friday))
                if due > now:
                    return replace(old, kind="regular", due=due, media="auto", text="", title="")
                if action == "reset":
                    raise Invalid("Штатный срок прошёл. Измените время или отмените замену")
            return replace(old, status="cancelled")
        if action != "save" or draft.status != "scheduled":
            raise Invalid("Недопустимое действие")
        if bool(draft.friday) != bool(old and old.friday):
            raise Invalid("Выберите существующий слот пятницы")
        draft.validate(now)
        day = self.local(draft.due).date()
        if day.weekday() == 4 and self.nominal(day) > now:
            self._slot(day, now)
        return draft

    def _write(self, post, now):
        values = (post.kind, post.due, post.media, post.text, post.title, post.status, now)
        if not post.id:
            return self.db.execute("""INSERT INTO posts(kind,due,media,text,title,status,updated,created)
                VALUES (?,?,?,?,?,?,?,?)""", (*values, now)).lastrowid
        self.db.execute("""UPDATE posts SET generation=generation+(kind<>? OR due<>? OR status<>?),
            kind=?,due=?,media=?,text=?,title=?,status=?,updated=?,revision=revision+1 WHERE id=?""",
            (post.kind, post.due, post.status, *values, post.id))
        return post.id

    def pairs(self, target):
        if target.status != "scheduled":
            return []
        day = self.local(target.due).date()
        return [Pair(target, other) for other in self.active()
                if target.id != other.id and self.local(other.due).date() == day]

    def _change(self, draft, action, approval):
        with self.transaction():
            now = self.now()
            post = self.get(self._write(self._prepare(draft, action, now), now))
            pairs = self.pairs(post)
            keys = tuple(pair.key for pair in pairs)
            if approval is None:
                raise Preview(pairs)
            if approval != keys:
                raise Invalid("Расписание изменилось. Проверьте конфликты ещё раз")
            self.db.executemany("INSERT OR IGNORE INTO conflicts(key) VALUES (?)",
                                [(key,) for key in keys])
            return post

    def preview(self, draft, action="save"):
        try:
            self._change(draft, action, None)
        except Preview as result:
            return result.pairs

    def save(self, draft, action="save", approval=()):
        return self._change(draft, action, approval)

    def approved(self, pair):
        return self.db.execute("SELECT 1 FROM conflicts WHERE key=?", (pair.key,)).fetchone() is not None

    def reminder(self):
        with self.transaction():
            now = self.now()
            for post in self.active():
                if post.due <= now:
                    continue
                if post.due > now + 48*3600:
                    break
                for pair in self.pairs(post):
                    if pair.other.due <= now:
                        continue
                    if self.db.execute("""UPDATE conflicts SET attempted=?
                            WHERE key=? AND attempted IS NULL""", (now, pair.key)).rowcount:
                        return pair

    def recover(self):
        with self.transaction():
            rows = self.db.execute("SELECT id FROM posts WHERE status='sending'").fetchall()
            self.db.execute("""UPDATE posts SET status='unknown',error='restart',updated=?
                                WHERE status='sending'""", (self.now(),))
            return [self.get(row[0]) for row in rows]

    def claim(self):
        with self.transaction():
            now = self.now()
            row = self.db.execute("""SELECT id FROM posts WHERE status='scheduled' AND due<=?
                ORDER BY kind='regular',due,kind DESC,id LIMIT 1""", (now,)).fetchone()
            if not row:
                return None
            post = self.get(row[0])
            status, error = "sending", None
            if now - post.due > GRACE:
                status, error = "missed", "late"
            elif post.kind != "regular" and any(not self.approved(p) for p in self.pairs(post)):
                status, error = "failed", "conflict"
            self.db.execute("""UPDATE posts SET status=?,error=?,updated=?,attempted=?
                WHERE id=? AND status='scheduled' AND revision=?""",
                (status, error, now, now if status == "sending" else None, post.id, post.revision))
            return self.get(post.id)

    def finish(self, post, status, message_id=None, error=None):
        with self.transaction():
            now = self.now()
            changed = self.db.execute("""UPDATE posts SET status=?,message_id=?,error=?,updated=?,sent=?
                WHERE id=? AND status='sending' AND revision=?""",
                (status, message_id, error, now, now if status == "sent" else None,
                 post.id, post.revision))
            if changed.rowcount != 1:
                raise StorageError("Невозможно зафиксировать результат")

    def notified(self, pair, success):
        with self.transaction():
            self.db.execute("UPDATE conflicts SET delivered=? WHERE key=?", (success, pair.key))


class Preview(Exception):
    def __init__(self, pairs):
        self.pairs = pairs


@dataclass(frozen=True)
class Pair:
    post: Post
    other: Post

    @property
    def key(self):
        # A new extra has no ID until insertion. The preview transaction rolls back.
        return "|".join(sorted(f"{p.id}:{p.generation}:{p.due}:{p.kind}"
                               for p in (self.post, self.other)))

    @property
    def level(self):
        return "Совпадение времени" if self.post.due == self.other.due else "Тот же день"
