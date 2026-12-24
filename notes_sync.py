"""jfshell's notes for the phone: what changed since it last asked, and what it changed itself.

The database is jfshell's (`~/.local/share/jfshell/db/notes/notes.db`). Every change of any note
there gets the next `changed` number, so one number is all a phone has to remember. The phone may
have been away for days: a text both sides changed is merged line by line, and where that cannot
be done both versions are kept.
"""

import difflib
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path

MAX_CHANGES = 200
MAX_TITLE, MAX_TEXT = 500, 40_000  # letters; a whole request has to stay under 64 KB
KEEP_OPS_SECONDS = 90 * 86400
BUSY_SECONDS = 5

_UID = re.compile(r"[0-9a-f][0-9a-f-]{7,63}")
_IMAGE = re.compile(r"[A-Za-z0-9_-]{1,80}\.(?:png|jpe?g|gif|webp|bmp|svg)")
_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (.*)$", re.S)
_COLUMNS = (
    "uid, content, description, CAST(strftime('%s', timestamp) AS INTEGER), images, "
    "pinned, app, remind_at, remind_interval, remind_remaining, repeat, snooze_at, "
    "trashed, changed, written"
)
_TIMES = ("remind_at", "remind_interval", "remind_remaining", "snooze_at", "trashed")
_REPEATS = ("", "daily", "weekly", "monthly")


class NotesError(Exception):
    """A sentence for the phone."""


def database_path():
    data = os.environ.get("XDG_DATA_HOME", "")
    folder = Path(data) if os.path.isabs(data) else Path.home() / ".local" / "share"
    return folder / "jfshell" / "db" / "notes" / "notes.db"


def merge(was, mine, theirs):
    """Both edits of `was`, or None when they changed the same lines in two ways.

    Lines both added at the same place are all kept: two people wrote on one shopping list.
    """
    base = was.split("\n")

    def edits(text):
        lines = text.split("\n")
        found = difflib.SequenceMatcher(None, base, lines, autojunk=False).get_opcodes()
        return [(i, j, lines[k:n]) for tag, i, j, k, n in found if tag != "equal"]

    left, right = edits(mine), edits(theirs)
    out, position = [], 0
    while left or right:
        if left and right:
            (a, b, my_lines), (c, d, their_lines) = left[0], right[0]
            if a == b == c == d:
                left[0] = (a, b, [line for line in my_lines if line not in their_lines])
            elif left[0] == right[0]:
                left.pop(0)
                continue
            elif a < d and c < b:
                return None
        first = right if not left or (right and right[0][:2] <= left[0][:2]) else left
        start, end, lines = first.pop(0)
        out += base[position:start] + lines
        position = end
    return "\n".join(out + base[position:])


def _whole(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**53:
        raise NotesError(f"{name} is not a number")
    return value


def _words(value, name, limit):
    if not isinstance(value, str) or len(value) > limit or "\0" in value:
        raise NotesError(f"{name} is not a text of up to {limit} letters")
    return value.replace("\r\n", "\n")


def _texts(found):
    texts = {}
    if "title" in found:
        texts["title"] = " ".join(_words(found["title"], "title", MAX_TITLE).split())
    if "text" in found:
        texts["text"] = _words(found["text"], "text", MAX_TEXT).rstrip()
    return texts


def parse_change(raw):
    """One change of the phone, checked: `op`, `uid`, `base`, `texts`, `was`, `fields`."""
    if not isinstance(raw, dict):
        raise NotesError("a change is an object")
    for name in ("op", "uid"):
        if not isinstance(raw.get(name), str) or not _UID.fullmatch(raw[name]):
            raise NotesError(f"bad {name}")
    was = raw.get("was") or {}
    if not isinstance(was, dict):
        raise NotesError("was is an object")
    fields = {name: _whole(raw[name], name) for name in _TIMES if name in raw}
    if "pinned" in raw:
        fields["pinned"] = int(bool(raw["pinned"]))
    if "repeat" in raw:
        if raw["repeat"] not in _REPEATS:
            raise NotesError("bad repeat")
        fields["repeat"] = raw["repeat"]
    return {
        "op": raw["op"],
        "uid": raw["uid"],
        "base": _whole(raw.get("base", 0), "base"),
        "texts": _texts(raw),
        "was": _texts(was),
        "fields": fields,
    }


def _split(content):
    found = _STAMP.match(content or "")
    return (found[1], found[2].strip()) if found else ("", (content or "").strip())


def _join(stamp, title):
    return f"{stamp or datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {title}"


def _as_json(row):
    created, title = _split(row[1])
    return {
        "uid": row[0],
        "title": title,
        "text": row[2] or "",
        "created": created,
        "updated": row[3] or 0,
        "images": json.loads(row[4]) if row[4] else [],
        "pinned": bool(row[5]),
        "app": row[6] or "",
        "remind_at": row[7] or 0,
        "remind_interval": row[8] or 0,
        "remind_remaining": row[9] or 0,
        "repeat": row[10] or "",
        "snooze_at": row[11] or 0,
        "trashed": row[12] or 0,
        "changed": row[13],
        "written": row[14],
    }


class NotesStore:
    """Every method blocks: run it in a thread."""

    def __init__(self, path=None):
        self._path = Path(path) if path else None

    @property
    def path(self):
        return self._path or database_path()

    def _open(self):
        try:
            db = sqlite3.connect(
                f"{self.path.as_uri()}?mode=rw",
                uri=True,
                timeout=BUSY_SECONDS,
                isolation_level=None,
            )
        except sqlite3.Error as err:
            raise NotesError(f"no notes of jfshell on this PC ({err})") from err
        try:
            columns = {row[1] for row in db.execute("PRAGMA table_info(notes)")}
            if not {"uid", "changed", "written"} <= columns:
                raise NotesError("jfshell on this PC is too old to sync its notes")
        except (NotesError, sqlite3.Error):
            db.close()
            raise
        return db

    def supported(self):
        try:
            self._open().close()
        except (NotesError, sqlite3.Error):
            return False
        return True

    def cursor(self):
        """The number of the last change."""
        db = self._open()
        try:
            return self._last(db)
        finally:
            db.close()

    @staticmethod
    def _last(db):
        query = (
            "SELECT COALESCE(MAX(changed), 0) FROM "
            "(SELECT changed FROM notes UNION ALL SELECT changed FROM deleted)"
        )
        return db.execute(query).fetchone()[0]

    def sync(self, since, changes=()):
        """Stores `changes` (of `parse_change`) and gives what is new after `since`.

        All of it or nothing is stored. A change that comes again, because its answer got lost,
        is known by its `op` and not made twice.
        """
        db = self._open()
        try:
            db.execute("BEGIN IMMEDIATE" if changes else "BEGIN")
            if changes:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS synced (op TEXT PRIMARY KEY, at INTEGER)"
                )
                now = int(time.time())
                db.execute("DELETE FROM synced WHERE at < ?", (now - KEEP_OPS_SECONDS,))
                for change in changes:
                    new = db.execute(
                        "INSERT OR IGNORE INTO synced VALUES (?, ?)", (change["op"], now)
                    ).rowcount
                    if new:
                        self._apply(db, change)
            last = self._last(db)
            # A number from the future: the database is another one, or an old copy of it.
            full = since <= 0 or since > last
            after = -1 if full else since
            notes = db.execute(
                f"SELECT {_COLUMNS} FROM notes WHERE changed > ? ORDER BY changed", (after,)
            ).fetchall()
            gone = db.execute(
                "SELECT uid FROM deleted WHERE changed > ? ORDER BY changed", (after,)
            ).fetchall()
            db.execute("COMMIT")
        except sqlite3.Error as err:
            raise NotesError(f"the notes could not be read: {err}") from err
        finally:
            db.close()  # rolls back what was not committed
        return {
            "cursor": last,
            "full": full,
            "notes": [_as_json(row) for row in notes],
            "deleted": [uid for (uid,) in gone],
        }

    def _next(self, db):
        return max(time.time_ns() // 1_000_000, self._last(db) + 1)

    def _apply(self, db, change):
        row = db.execute(
            f"SELECT {_COLUMNS} FROM notes WHERE uid = ?", (change["uid"],)
        ).fetchone()
        texts, fields = change["texts"], dict(change["fields"])
        if fields.get("trashed"):
            fields["trashed"] = int(time.time())
        if row is None:
            # New, or deleted here meanwhile: then only what was written brings it back.
            whole = {"title": "", "text": "", **change["was"], **texts}
            if texts and any(whole.values()):
                self._insert(db, change["uid"], whole, fields)
            return
        now = _as_json(row)
        written = {}
        for name, mine in texts.items():
            was = change["was"].get(name)
            if now[name] == mine:
                continue
            if was is None or now[name] == was:
                written[name] = mine
                continue
            both = merge(was, mine, now[name]) if name == "text" else None
            if both is None:
                copy = {"title": now["title"], "text": now["text"], **change["was"], **texts}
                copy["title"] = f"{copy['title']} (phone)".strip()
                self._insert(db, uuid.uuid4().hex, copy, {})
                written = {}
                break
            written[name] = both
        seen = change["was"] == {"title": now["title"], "text": now["text"]}
        if fields.get("trashed") and now["written"] > change["base"] and not seen:
            del fields["trashed"]  # somebody wrote in it here since the phone saw it
        if written and now["trashed"] and "trashed" not in fields:
            fields["trashed"] = 0
        store = {name: value for name, value in fields.items() if now[name] != value}
        if written:
            store["content"] = _join(now["created"], written.get("title", now["title"]))
            store["description"] = written.get("text", now["text"])
        if not store:
            return
        store["changed"] = self._next(db)
        if written:
            store["written"] = store["changed"]
        names = ", ".join(f"{name} = ?" for name in store)
        stamp = ", timestamp = CURRENT_TIMESTAMP" if written else ""
        db.execute(
            f"UPDATE notes SET {names}{stamp} WHERE uid = ?",
            (*store.values(), change["uid"]),
        )

    def _insert(self, db, uid, texts, fields):
        changed = self._next(db)
        store = {
            **fields,
            "content": _join("", texts["title"]),
            "description": texts["text"],
            "images": "[]",
            "uid": uid,
            "changed": changed,
            "written": changed,
        }
        db.execute("DELETE FROM deleted WHERE uid = ?", (uid,))
        db.execute(
            f"INSERT INTO notes ({', '.join(store)}) "
            f"VALUES ({', '.join('?' * len(store))})",
            tuple(store.values()),
        )

    def image(self, name):
        """The file of an image, or None."""
        if not _IMAGE.fullmatch(name):
            return None
        path = self.path.parent / "images" / name
        return path if path.is_file() else None


class NotesWatch:
    """Tells when jfshell or another phone changed a note."""

    def __init__(self, store):
        self._store = store
        self._stamp = None
        self._cursor = None

    def poll(self):
        """The number of the last change when it is a new one, else None (blocking)."""
        try:
            found = self._store.path.stat()
        except OSError:
            return None
        stamp = (found.st_mtime_ns, found.st_size, found.st_ino)
        if stamp == self._stamp:
            return None
        try:
            cursor = self._store.cursor()
        except (NotesError, sqlite3.Error):
            return None  # busy or too old: asked again next time
        self._stamp = stamp
        if cursor == self._cursor:
            return None
        self._cursor = cursor
        return cursor
