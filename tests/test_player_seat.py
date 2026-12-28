"""Tests: the mouse and keyboard of a game with a seat of its own (player_seat)."""

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import player_seat as ps  # noqa: E402


class Jff:
    def __init__(self):
        self.log, self.go = [], threading.Event()

    def request(self, line):
        self.go.wait(5)
        self.log.append(line.removeprefix("seat player1 "))
        return {"ok": True}

    def heard(self, count):
        self.go.set()
        until = time.monotonic() + 5
        while len(self.log) < count and time.monotonic() < until:
            time.sleep(0.01)
        time.sleep(0.05)  # nothing more comes
        return self.log


def hand():
    jff = Jff()
    return jff, ps.SeatInput(jff, "player1")


def test_everything_keeps_its_order_and_moves_add_up():
    jff, it = hand()
    it.click("BTN_RIGHT", "press")  # jff is busy with this one
    time.sleep(0.05)
    it.move(1, 1)
    it.move(20.4, 30)
    it.mouse_move(2, 0)
    it.mouse_move(3, -1)
    it.key("KEY_W", True)
    it.mouse_move(1, 1)
    assert jff.heard(5) == [
        "press code:273", "move 20 30", "move-rel 5 -1", "hold-key code:17", "move-rel 1 1",
    ]  # fmt: skip


def test_parts_of_a_pixel_are_not_lost():
    jff, it = hand()
    jff.go.set()
    for _ in range(10):
        it.mouse_move(0.4, 0)
        time.sleep(0.01)
    jff.heard(4)
    assert sum(int(line.split()[1]) for line in jff.log) == 4


def test_keys_buttons_and_the_wheel():
    jff, it = hand()
    it.press_key("C-KEY_V")
    it.click("BTN_SIDE")
    it.scroll("down", 120)
    it.type_text("a b")
    assert jff.heard(11) == [
        "hold-key code:29", "hold-key code:47", "release-key code:47", "release-key code:29",
        "press code:275", "release code:275", "scroll down 100", "scroll down 20",
        "type-key a", "type-key space", "type-key b",
    ]  # fmt: skip


def test_what_is_held_is_let_go_where_it_was_pressed():
    class Log(list):
        def key(self, name, down):
            self.append((name, down))

    pc, game = Log(), Log()
    now = [game]
    phone = ps.PhoneInput(lambda: now[0])
    phone.key("KEY_W", True)
    now[0] = pc
    phone.key("KEY_W", False)
    phone.key("KEY_A", True)
    assert game == [("KEY_W", True), ("KEY_W", False)] and pc == [("KEY_A", True)]


def test_free_seats():
    assert ps.free_seat({None, "player1", "player3"}) == "player2"
    assert ps.free_seat(set(ps.SEATS)) is None
