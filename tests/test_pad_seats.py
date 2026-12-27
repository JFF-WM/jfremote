"""Tests: who is which player (pad_seats)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pad_seats import STAY_S, PadSeats  # noqa: E402


class Keys:
    def __init__(self):
        self.pads, self.reset = [0, 1, 2, 3], []

    def gamepads(self):
        return list(self.pads)

    def gamepad_reset(self, player):
        self.reset.append(player)

    def gamepad_close(self, player):
        self.pads.remove(player)


@pytest.fixture
def seats():
    seats = PadSeats(Keys(), lambda: seats.now)
    seats.now = 0.0
    return seats


def test_two_phones_are_two_players(seats):
    assert seats.take("a", "phone", 0) == (0, True)
    assert seats.take("b", "tablet", 0) == (1, True)
    assert seats.take("a", "phone", 1) == (2, True)
    assert seats.take("b", "tablet", 0) == (1, False)
    assert seats.user(1) == ("b", 0) and seats.user(2) == ("a", 1) and seats.user(3) is None
    assert seats.take("c", "tv", 0) == (3, True)
    assert seats.take("d", "fifth", 0) is None
    with pytest.raises(ValueError):
        seats.take("a", "phone", 4)


def test_letting_go_is_not_joining(seats):
    assert seats.take("a", "phone", 0, plays=False) is None
    seats.take("a", "phone", 0)
    assert seats.take("a", "phone", 0, plays=False) == (0, False)


def test_a_phone_that_drops_gets_its_place_back(seats):
    seats.take("a", "phone", 0)
    seats.take("b", "tablet", 0)
    seats.let_go("a")
    assert seats._keys.reset == [0]
    assert seats.take("c", "tv", 0) == (2, True)  # it is waited for
    assert seats.take("a2", "phone", 0) == (0, False)
    seats.let_go("a")  # the old connection ends late
    assert seats.user(0) == ("a2", 0)


def test_after_a_while_it_is_not_waited_for(seats):
    seats.take("a", "phone", 0)
    seats.take("b", "tablet", 0)
    seats.let_go("b")
    seats.close_spare()
    assert seats._keys.pads == [0, 1]
    seats.now = STAY_S
    seats.let_go("a")
    seats.close_spare()
    assert seats._keys.pads == [0] and list(seats._seats) == [0]


def test_alone_with_another_phone_is_the_first_player(seats):
    seats.take("a", "phone", 0)
    seats.let_go("a")
    assert seats.take("b", "tablet", 0) == (0, True)
    assert seats.take("a2", "phone", 0) == (1, True)


def test_leaving_frees_the_place(seats):
    seats.take("a", "phone", 0)
    seats.take("a", "phone", 1)
    seats.take("b", "tablet", 0)
    seats.let_go("a", 1, left=True)
    seats.close_spare()
    assert seats._keys.pads == [0, 2]
    assert seats.take("c", "tv", 0) == (1, True)
    seats.let_go("a", left=True)
    assert seats.take("d", "other", 0) == (0, True) and seats.user(2) == ("b", 0)
