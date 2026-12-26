"""Tests: what a game asks of the virtual gamepad's motors (virtual_input), without a /dev/uinput."""

import socket
import struct
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ff = pytest.importorskip("evdev.ff")

from virtual_input import Vibration, VibrationReader  # noqa: E402

EV_FF, EV_UINPUT = 0x15, 0x0101


class Kernel:
    """The other end of the pad: hands out the uploads and hears the answers."""

    def __init__(self):
        self.waiting, self.answered, self.motors = {}, [], []
        self.end, pad = socket.socketpair()
        self.pad = pad
        pad.setblocking(False)
        self.reader = VibrationReader(pad.fileno(), ff, lambda *m: self.motors.append(m), self.ioctl)
        self.reader.start()

    def ioctl(self, _fd, request, arg):
        number, size = request & 0xFF, request >> 16 & 0x3FFF
        assert size == (104 if number < 202 else 12)  # as the C structs are on 64 bit
        if number in (200, 202):
            kind, *rest = self.waiting[arg.request_id]
            if number == 200:
                arg.effect.type, arg.effect.id = 0x50, kind
                motors = arg.effect.u.ff_rumble_effect
                motors.strong_magnitude, motors.weak_magnitude, arg.effect.ff_replay.length = rest
            else:
                arg.effect_id = kind
        else:
            self.answered.append((arg.request_id, arg.retval))

    def event(self, kind, code, value):
        self.end.send(struct.pack("@llHHi", 0, 0, kind, code, value))

    def upload(self, request, effect, strong, weak, ms):
        self.waiting[request] = (effect, strong, weak, ms)
        self.event(EV_UINPUT, 1, request)

    def wait(self, what, count):
        end = time.monotonic() + 2
        while len(what) < count and time.monotonic() < end:
            time.sleep(0.005)
        assert len(what) == count
        return what[-1]


@pytest.fixture
def kernel():
    kernel = Kernel()
    yield kernel
    kernel.reader.stop()
    assert not kernel.reader.is_alive()


def test_a_game_makes_the_pad_vibrate(kernel):
    kernel.upload(0, 4, 40000, 20000, 500)
    assert kernel.wait(kernel.answered, 1) == (0, 0)
    kernel.event(EV_FF, 4, 1)
    strong, weak, seconds = kernel.wait(kernel.motors, 2)
    assert (strong, weak) == (40000, 20000) and 0.4 < seconds <= 0.5
    kernel.event(EV_FF, 4, 0)
    assert kernel.wait(kernel.motors, 3) == (0, 0, 0.0)


def test_every_request_is_answered_not_only_the_first(kernel):
    kernel.upload(0, 0, 1, 1, 10)
    kernel.upload(3, 1, 1, 1, 10)
    kernel.wait(kernel.answered, 2)
    assert kernel.answered == [(0, 0), (3, 0)]


def test_a_game_that_leaves_stops_it(kernel):
    kernel.upload(0, 2, 9000, 0, 0)
    kernel.event(EV_FF, 2, 1)
    assert kernel.wait(kernel.motors, 2) == (9000, 0, None)
    kernel.waiting[1] = (2,)
    kernel.event(EV_UINPUT, 2, 1)
    assert kernel.wait(kernel.motors, 3) == (0, 0, 0.0)
    assert kernel.answered[-1] == (1, 0)


def test_effects_add_up_and_end():
    vibration = Vibration()
    vibration.upload(0, 40000, 0, 30)
    vibration.upload(1, 40000, 500, 0)
    vibration.play(0, 1)
    vibration.play(1, 1)
    assert vibration.now() == (65535, 500, None)
    time.sleep(0.04)
    assert vibration.now() == (40000, 500, None)
    vibration.upload(1, 100, 100, 0)  # changed while it plays
    assert vibration.now() == (100, 100, None)
    vibration.play(9, 1)  # never uploaded
    vibration.erase(1)
    assert vibration.now() == (0, 0, 0.0)
