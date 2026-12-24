"""Tests: jfshell's notes synced with a phone (notes_sync)."""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import notes_sync as ns  # noqa: E402

# As jfshell makes them (_notes_manager.py)
SCHEMA = """
CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT NOT NULL,
  timestamp DATETIME DEFAULT CURRENT_TIMESTAMP, description TEXT DEFAULT '',
  remind_at INTEGER DEFAULT 0, remind_interval INTEGER DEFAULT 0,
  remind_remaining INTEGER DEFAULT 0, images TEXT DEFAULT '', pinned INTEGER DEFAULT 0,
  app TEXT DEFAULT '', repeat TEXT DEFAULT '', snooze_at INTEGER DEFAULT 0,
  trashed INTEGER DEFAULT 0, words TEXT DEFAULT '', uid TEXT DEFAULT '',
  changed INTEGER DEFAULT 0, written INTEGER DEFAULT 0);
CREATE TABLE deleted (uid TEXT PRIMARY KEY, changed INTEGER NOT NULL);
"""
A, B = "a" * 32, "b" * 32
LIST = "- [ ] milk\n- [ ] bread\n- [ ] eggs"
ops = iter(range(10**7, 10**8))


class Pc:
    """The database, changed as jfshell does it."""

    def __init__(self, path):
        self.store = ns.NotesStore(path)
        with sqlite3.connect(path) as db:
            db.executescript(SCHEMA)

    def run(self, line, *values):
        with sqlite3.connect(self.store.path) as db:
            db.execute(line, values)

    def add(self, uid, title, text="", changed=10):
        self.run(
            "INSERT INTO notes (content, description, uid, changed, written) "
            "VALUES (?, ?, ?, ?, ?)",
            f"2026-12-23 10:00:00 {title}", text, uid, changed, changed,
        )  # fmt: skip

    def write(self, uid, text, changed):
        self.run(
            "UPDATE notes SET description = ?, changed = ?, written = ? WHERE uid = ?",
            text, changed, changed, uid,
        )  # fmt: skip

    def notes(self):
        return {note["uid"]: note for note in self.store.sync(0)["notes"]}

    def text(self, uid=A):
        return self.notes()[uid]["text"]


@pytest.fixture
def pc(tmp_path):
    return Pc(tmp_path / "notes.db")


def change(uid=A, base=10, **rest):
    return ns.parse_change({"op": str(next(ops)), "uid": uid, "base": base, **rest})


def test_only_what_is_new(pc):
    pc.add(A, "one", "x", 10)
    pc.add(B, "two", "", 20)
    first = pc.store.sync(0)
    assert first["cursor"] == 20 and first["full"] and len(first["notes"]) == 2
    note = first["notes"][0]
    assert (note["title"], note["text"], note["created"]) == ("one", "x", "2026-12-23 10:00:00")
    assert pc.store.sync(20) == {"cursor": 20, "full": False, "notes": [], "deleted": []}
    pc.write(A, "y", 21)
    pc.run("DELETE FROM notes WHERE uid = ?", B)
    pc.run("INSERT INTO deleted VALUES (?, 22)", B)
    later = pc.store.sync(20)
    assert [n["text"] for n in later["notes"]] == ["y"] and later["deleted"] == [B]
    assert later["cursor"] == 22


def test_another_database_is_sent_whole(pc):
    pc.add(A, "one")
    assert pc.store.sync(999)["full"]


def test_a_new_note_and_its_fields(pc):
    found = pc.store.sync(0, [change(A, 0, title=" new\n one ", text="t", pinned=True, remind_at=50)])
    (note,) = found["notes"]
    assert (note["title"], note["text"], note["pinned"], note["remind_at"]) == ("new one", "t", True, 50)
    assert note["changed"] == note["written"] == found["cursor"] > 10**12 and note["created"]


def test_a_change_sent_twice_is_made_once(pc):
    pc.add(A, "l", LIST)
    pc.write(A, LIST + "\n- [ ] tea", 20)
    again = change(text=LIST + "\n- [ ] salt", was={"text": LIST})
    first = pc.store.sync(10, [again])
    assert pc.store.sync(10, [again]) == first
    assert pc.text().count("salt") == 1


def test_ticks_and_items_of_both_sides(pc):
    pc.add(A, "l", LIST)
    pc.write(A, LIST.replace("[ ] milk", "[x] milk") + "\n- [ ] tea", 20)
    mine = LIST.replace("[ ] eggs", "[x] eggs") + "\n- [ ] salt"
    pc.store.sync(10, [change(text=mine, was={"text": LIST})])
    assert len(pc.notes()) == 1
    text = pc.text()
    assert "- [x] milk\n- [ ] bread\n- [x] eggs\n" in text
    assert "- [ ] tea" in text and "- [ ] salt" in text


def test_the_same_line_written_twice_keeps_both(pc):
    pc.add(A, "l", "one\ntwo")
    pc.write(A, "one\nPC", 20)
    pc.store.sync(10, [change(text="one\nphone", was={"text": "one\ntwo"})])
    notes = pc.notes()
    assert pc.text() == "one\nPC" and len(notes) == 2
    (copy,) = [note for uid, note in notes.items() if uid != A]
    assert (copy["title"], copy["text"]) == ("l (phone)", "one\nphone")


def test_two_titles_keep_both(pc):
    pc.add(A, "PC")
    pc.store.sync(0, [change(title="phone", was={"title": "old"})])
    assert sorted(n["title"] for n in pc.notes().values()) == ["PC", "phone (phone)"]


def test_a_pin_does_not_touch_the_text(pc):
    pc.add(A, "l", "x")
    pc.write(A, "new", 20)
    pc.store.sync(0, [change(pinned=True)])
    note = pc.notes()[A]
    assert note["pinned"] and note["text"] == "new" and note["written"] == 20 < note["changed"]


def test_nothing_new_is_no_change(pc):
    pc.add(A, "l", "x")
    assert pc.store.sync(0, [change(title="l", text="x", pinned=False)])["cursor"] == 10


def test_the_trash(pc):
    pc.add(A, "l", "x")
    pc.store.sync(0, [change(trashed=1)])
    assert pc.notes()[A]["trashed"] > 10**9
    # written on the phone meanwhile: it is wanted
    pc.store.sync(0, [change(text="y", was={"text": "x"})])
    assert pc.notes()[A]["trashed"] == 0


def test_a_note_written_here_is_not_thrown_away(pc):
    pc.add(A, "l", "x")
    pc.write(A, "important", 20)
    pc.store.sync(0, [change(trashed=1)])
    assert pc.notes()[A]["trashed"] == 0


def test_what_the_phone_wrote_itself_can_be_thrown_away(pc):
    pc.add(A, "l", "x")
    pc.store.sync(0, [change(text="y", was={"title": "l", "text": "x"})])
    # its answer got lost: the phone still has the old number
    pc.store.sync(0, [change(trashed=1, was={"title": "l", "text": "y"})])
    assert pc.notes()[A]["trashed"] > 0


def test_a_deleted_note(pc):
    pc.run("INSERT INTO deleted VALUES (?, 30)", A)
    pc.store.sync(0, [change(pinned=True)])
    assert pc.notes() == {}
    pc.store.sync(0, [change(text="y", was={"title": "l", "text": "x"})])
    assert (pc.notes()[A]["title"], pc.text()) == ("l", "y")
    assert pc.store.sync(0)["deleted"] == []


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "x"}, {"uid": "../../etc"}, {"base": -1}, {"title": 3}, {"text": "x" * 40_001},
        {"repeat": "hourly"}, {"remind_at": "1"}, {"remind_at": True}, {"was": ["x"]}, {"text": "\0"},
    ],
)  # fmt: skip
def test_bad_changes(bad):
    with pytest.raises(ns.NotesError):
        ns.parse_change({"op": "1" * 8, "uid": A, **bad})


def test_all_or_nothing(pc, monkeypatch):
    pc.add(A, "l", "x")

    def fail(*_):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(pc.store, "_insert", fail)
    changes = [change(text="y", was={"text": "x"}), change(B, 0, title="new")]
    with pytest.raises(ns.NotesError):
        pc.store.sync(0, changes)
    monkeypatch.undo()
    assert pc.text() == "x"
    pc.store.sync(0, changes)
    assert pc.text() == "y" and B in pc.notes()


def test_without_a_jfshell_that_syncs(tmp_path):
    missing = ns.NotesStore(tmp_path / "none.db")
    assert not missing.supported() and not missing.path.exists()
    old = ns.NotesStore(tmp_path / "old.db")
    with sqlite3.connect(old.path) as db:
        db.execute("CREATE TABLE notes (id INTEGER, content TEXT)")
    assert not old.supported()
    with pytest.raises(ns.NotesError):
        old.sync(0)


def test_images(pc):
    folder = pc.store.path.parent / "images"
    folder.mkdir()
    (folder / "abc.png").write_bytes(b"x")
    (pc.store.path.parent / "secret.png").write_bytes(b"x")
    assert pc.store.image("abc.png") == folder / "abc.png"
    for name in ("../secret.png", "none.png", "abc.txt", ".png", "abc.png\n"):
        assert pc.store.image(name) is None


def test_watching(pc):
    watch = ns.NotesWatch(pc.store)
    pc.add(A, "l")
    assert watch.poll() == 10 and watch.poll() is None
    pc.write(A, "x", 20)
    os.utime(pc.store.path, ns=(1, 1))
    assert watch.poll() == 20 and watch.poll() is None
    # something else in the file
    pc.run("UPDATE notes SET words = 'w'")
    assert watch.poll() is None


@pytest.mark.parametrize(
    "was, mine, theirs, both",
    [
        ("a", "a\nb", "a\nc", "a\nc\nb"),
        ("a\nb\nc", "a\nc", "a\nb\nC", "a\nC"),
        ("a\nb", "X\nb", "a\nY", "X\nY"),
        ("a", "b", "b", "b"),
        ("", "x", "", "x"),
        ("a", "b", "c", None),
        ("a\nb", "a", "a\nB", None),
    ],
)
def test_merge(was, mine, theirs, both):
    assert ns.merge(was, mine, theirs) == both
