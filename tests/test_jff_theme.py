"""Tests: following jff's theme (jff_theme)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jff_ipc import JffError  # noqa: E402
from jff_theme import ThemeWatch  # noqa: E402

DARK = {"mode": "dark", "dark": {"base": "#14171f"}, "light": {"base": "#e9eaf0"}}
LIGHT = {**DARK, "mode": "light"}


class FakeJff:
    def __init__(self, answer):
        self.answer = answer

    def request(self, line):
        assert line == "theme"
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"ok": True, "theme": self.answer}


def test_only_changes_are_told():
    jff = FakeJff(DARK)
    watch = ThemeWatch(jff)
    assert watch.poll() == (True, DARK)
    assert watch.poll() == (False, DARK)
    jff.answer = LIGHT
    assert watch.poll() == (True, LIGHT)


def test_the_colours_stay_while_jff_is_away():
    jff = FakeJff(JffError("cannot talk to jff: refused"))
    watch = ThemeWatch(jff)
    assert watch.poll() == (False, None)
    jff.answer = DARK
    assert watch.poll() == (True, DARK)
    jff.answer = JffError("cannot talk to jff: refused")
    assert watch.poll() == (False, DARK)
    jff.answer = DARK
    assert watch.poll() == (False, DARK)


def test_an_old_jff_has_no_theme():
    watch = ThemeWatch(FakeJff(JffError('unknown command "theme", commands: windows')))
    assert watch.poll() == (True, None)
    assert watch.poll() == (False, None)
