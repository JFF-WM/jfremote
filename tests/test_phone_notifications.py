"""Tests: the phone's notifications on the desktop (jfremote_notifications)."""

import sys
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
