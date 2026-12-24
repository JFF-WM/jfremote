"""Tests: the phone's notifications on the desktop (jfremote_notifications)."""

import base64
import os
import struct
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jfremote_notifications as notes  # noqa: E402


def test_a_notification_is_cleaned_and_named():
    note = notes.parse({"app": "WhatsApp", "title": "Ana", "text": "oi,\n tudo bem?"})
    assert note == {"app": "WhatsApp", "title": "Ana", "text": "oi,\ntudo bem?"}


def test_nothing_to_show_is_refused():
    assert notes.parse(None) is None
    assert notes.parse([]) is None
    assert notes.parse("text") is None
    assert notes.parse({}) is None
    assert notes.parse({"app": "X", "title": "  ", "text": "\x00\x01"}) is None
    # numbers and lists are not text
    assert notes.parse({"title": 5, "text": ["a"]}) is None


def test_a_missing_app_is_the_phone():
    assert notes.parse({"title": "t"})["app"] == "Phone"


def test_control_characters_and_text_direction_tricks_are_removed():
    note = notes.parse({"title": "a\x1b[31mb\u202egnp.exe", "text": "x\x07y"})
    assert note["title"] == "a [31mbgnp.exe"
    assert note["text"] == "x y"


def test_long_text_is_cut():
    note = notes.parse({"app": "a" * 500, "title": "t" * 500, "text": "x" * 5000})
    assert len(note["app"]) == notes.APP_MAX
    assert len(note["title"]) == notes.TITLE_MAX
    assert len(note["text"]) == notes.TEXT_MAX
    assert note["text"].endswith("\u2026")


def test_the_command_keeps_the_phones_text_out_of_options_and_markup():
    note = notes.parse(
        {
            "app": "--evil",
            "title": "--urgency=critical",
            "text": "<b>hi</b> & <a href='x'>y</a>",
        }
    )
    args = notes.command(note, "/usr/bin/notify-send")
    sep = args.index("--")
    # everything the phone wrote is an option value (--app-name=…) or after the separator
    assert args[1] == "--app-name=--evil"
    assert all(arg.startswith("--") for arg in args[1:sep])
    assert args[sep + 1] == "--urgency=critical"
    assert (
        args[sep + 2]
        == "&lt;b&gt;hi&lt;/b&gt; &amp; &lt;a href=&#x27;x&#x27;&gt;y&lt;/a&gt;"
    )


def test_without_a_title_the_app_is_the_summary():
    args = notes.command({"app": "Gmail", "title": "", "text": "new mail"}, "n")
    assert args[args.index("--") + 1] == "Gmail"


def test_show_says_when_notify_send_is_missing():
    assert (
        notes.show({"app": "a", "title": "t", "text": ""}, which=lambda name: None)
        is False
    )


def test_show_starts_notify_send():
    ran = []
    done = []

    def run(args, **kwargs):
        ran.append(args)
        done.append(True)

    assert notes.show(
        {"app": "a", "title": "t", "text": "x"}, which=lambda name: "/bin/ns", run=run
    )
    for _ in range(100):
        if done:
            break
        import time

        time.sleep(0.01)
    assert ran and ran[0][0] == "/bin/ns"


def test_a_phone_that_floods_is_slowed_down():
    limiter = notes.RateLimiter(limit=3, window=10)
    assert [limiter.allow("a", t) for t in (0, 1, 2)] == [True, True, True]
    assert limiter.allow("a", 3) is False
    assert limiter.wait("a", 3) >= 1
    # another phone is not affected
    assert limiter.allow("b", 3) is True
    # after the window it may go on: the first one counted (at 0) is out, the others are not
    assert limiter.allow("a", 10.5) is True
    assert limiter.allow("a", 10.6) is False
    assert limiter.wait("a", 12.5) == 0
    assert limiter.allow("a", 12.5) is True


def png(width=96, height=96):
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", width, height) + b"rest"


def jpeg(width=640, height=480):
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF" + bytes(10)
    # a Huffman table before the frame: its marker is in the frame headers' range
    table = b"\xff\xc4" + struct.pack(">H", 5) + b"abc"
    frame = b"\xff\xc0" + struct.pack(">HBHH", 17, 8, height, width) + bytes(12)
    return b"\xff\xd8" + app0 + table + frame + b"\xff\xda"


def sent(data):
    return base64.urlsafe_b64encode(data).decode()


def test_the_pictures_are_read():
    note = notes.parse({"title": "Ana", "icon": sent(png()), "picture": sent(jpeg())})
    assert note["icon"] == png()
    assert note["picture"] == jpeg()
    assert notes.picture_size(jpeg()) == ("jpg", 640, 480)


def test_a_bad_picture_is_left_out_and_the_words_stay():
    bad = [
        5,
        "",
        "not base64!",
        sent(b"<svg/>"),
        sent(b"GIF89a"),
        sent(png(50000, 50000)),
        sent(jpeg(65000, 10)),
        sent(png(0, 5)),
        sent(png()[:18]),
        sent(jpeg()[:20]),
        sent(b"\xff\xd8" + b"\xff\xe0\x00\x00" * 50),
        sent(png() + bytes(notes.PICTURE_BYTES)),
    ]
    for value in bad:
        assert notes.parse({"app": "X", "title": "t", "icon": value}) == {
            "app": "X",
            "title": "t",
            "text": "",
        }


def test_pictures_are_private_files_and_the_same_one_is_kept_once(tmp_path):
    folder = tmp_path / "pictures"
    path = notes.save_picture(png(), folder)
    assert path.read_bytes() == png() and path.suffix == ".png"
    assert folder.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600
    assert notes.save_picture(png(), folder) == path
    assert notes.save_picture(jpeg(), folder).suffix == ".jpg"
    assert len(list(folder.iterdir())) == 2


def test_old_pictures_go(tmp_path, monkeypatch):
    day = 86400
    old = notes.save_picture(png(1, 1), tmp_path, now=0)
    used = notes.save_picture(png(2, 2), tmp_path, now=0)
    notes.save_picture(png(2, 2), tmp_path, now=6 * day)
    notes.forget_old_pictures(tmp_path, now=8 * day)
    assert not old.exists() and used.exists()
    monkeypatch.setattr(notes, "PICTURES_KEPT", 2)
    for side in (3, 4):
        notes.save_picture(png(side, side), tmp_path, now=(4 + side) * day)
    notes.forget_old_pictures(tmp_path, now=8 * day)
    assert not used.exists() and len(os.listdir(tmp_path)) == 2


def shown(note, folder, with_pictures):
    ran, done = [], threading.Event()

    def run(args, **kwargs):
        ran.append(args)
        done.set()

    def pictures(*args):
        try:
            with_pictures(*args)
        except Exception:
            raise
        else:
            done.set()

    assert notes.show(note, lambda name: "ns", run, pictures, folder)
    assert done.wait(5)
    return ran


def test_a_note_with_pictures_is_shown_with_them(tmp_path):
    got = []
    note = notes.parse({"title": "Ana", "icon": sent(png()), "picture": sent(jpeg())})
    ran = shown(note, tmp_path, lambda *args: got.append(args))
    assert ran == []
    assert got[0][1].read_bytes() == png() and got[0][2].read_bytes() == jpeg()


def test_when_the_pictures_fail_the_words_are_still_shown(tmp_path):
    def fail(*args):
        raise RuntimeError("no session bus")

    note = notes.parse({"title": "Ana", "icon": sent(png())})
    ran = shown(note, tmp_path, fail)
    assert len(ran) == 1 and "Ana" in ran[0]
