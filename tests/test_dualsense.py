"""Tests: the virtual DualSense (dualsense.py) against the other end of /dev/uhid, without one."""

import os
import socket
import struct
import sys
import time
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dualsense  # noqa: E402


class Kernel:
    def __init__(self, monkeypatch):
        self.end, pad = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.end.settimeout(2)
        pad.setblocking(False)
        real = os.open
        monkeypatch.setattr(
            dualsense.os, "open", lambda path, *a: pad.detach() if path == dualsense.DEVICE else real(path, *a)
        )
        self.motors = []
        self.pad = dualsense.DualSense(1, lambda *motors: self.motors.append(motors))
        self.created = self.end.recv(5000)

    def tell(self, kind, data=b""):
        self.end.send((struct.pack("=I", kind) + data).ljust(4380, b"\0"))

    def report(self, wanted=lambda state: True):
        """The state of the next report that is `wanted`, its checksum looked at."""
        end = time.monotonic() + 3
        while time.monotonic() < end:
            event = self.end.recv(5000)
            kind, size = struct.unpack_from("=IH", event)
            assert (kind, size, len(event)) == (12, 78, 84)
            report = event[6:]
            assert zlib.crc32(b"\xa1" + report[:-4]) == int.from_bytes(report[-4:], "little")
            if wanted(report[2:]):
                return report[2:]
        raise AssertionError("no such report")

    def start(self):
        self.tell(2)
        return self.report()


@pytest.fixture
def kernel(monkeypatch):
    kernel = Kernel(monkeypatch)
    yield kernel
    kernel.pad.close()
    assert not kernel.pad.is_alive()


def test_it_introduces_itself(kernel):
    assert struct.unpack_from("=I", kernel.created)[0] == 11
    assert b"02:6a:66:72:00:01" in kernel.created
    for number, size in ((0x05, 41), (0x09, 20), (0x20, 64)):
        kernel.tell(9, struct.pack("=IB", 77, number))
        kind, request, error, length = struct.unpack_from("=IIHH", event := kernel.end.recv(5000))
        assert (kind, request, error, length) == (10, 77, 0, size) and event[12] == number
        assert zlib.crc32(b"\xa3" + event[12:-4]) == int.from_bytes(event[-4:], "little")
    kernel.tell(9, struct.pack("=IB", 78, 0x99))
    assert struct.unpack_from("=IIHH", kernel.end.recv(5000)) == (10, 78, 22, 0)


def test_what_is_held_before_the_driver_is_ready_is_told_then(kernel):
    kernel.pad.button("BTN_SOUTH", True)
    kernel.pad.state(32767, -32768, 0, 0, 255, 0, 1, 1)
    state = kernel.start()
    assert list(state[:6]) == [255, 0, 128, 128, 255, 0]
    assert state[7:10] == bytes([0x20 | 3, 0x04, 0])
    kernel.pad.reset()
    assert list(kernel.report(lambda s: s[7] == 8)[:6]) == [128, 128, 128, 128, 0, 0]


def test_motion_goes_by_the_phones_clock_and_ends_without_news(kernel):
    kernel.start()
    gyro = lambda state: struct.unpack_from("<6hI", state, 15)  # noqa: E731
    kernel.pad.motion(1_000_000, (10, 0, -10), (0, 9.80665, 0))
    first = gyro(kernel.report(lambda s: gyro(s)[0]))
    kernel.pad.motion(1_004_000, (11, 0, 0), (0, 9.80665, 0))
    second = gyro(kernel.report(lambda s: gyro(s)[0] == 220))
    assert first[:6] == (200, 0, -200, 0, 10000, 0)
    assert abs(second[6] - first[6] - 12000) <= 1  # in thirds of a microsecond
    assert gyro(kernel.report(lambda s: gyro(s)[0] == 0))[4] == 10000


def test_fingers(kernel):
    kernel.start()
    kernel.pad.touch(0, True, 0.5, 0.25)
    kernel.pad.touch(0, True, 2.0, 2.0)
    kernel.pad.touch(0, False, 0, 0)
    kernel.pad.touch(0, True, 0.0, 0.0)
    point = lambda state: (state[32], int.from_bytes(state[33:36], "little"))  # noqa: E731
    seen = []
    while len(seen) < 4:
        at = point(kernel.report(lambda s: s[33:36] != b"\0\0\0" or seen))
        if at not in seen:
            seen.append(at)
    assert seen == [(1, 270 << 12 | 960), (1, 1079 << 12 | 1919), (0x81, 1079 << 12 | 1919), (2, 0)]


def test_vibration_from_the_driver_and_from_programs():
    driver, program = bytearray(78), bytearray(78)
    driver[0:3] = 0x31, 0x50, 0x10
    driver[3 + 38], driver[3 + 2], driver[3 + 3] = 0x04, 10, 255
    program[0:3] = 0x31, 0x02, 0x03
    program[2 + 2], program[2 + 3] = 1, 2
    assert dualsense.asked_motors(driver) == (65535, 2570)
    assert dualsense.asked_motors(program) == (514, 257)
    lights = bytearray(78)
    lights[0:3], lights[4] = (0x31, 0x50, 0x10), 0x04
    assert dualsense.asked_motors(lights) is None
    program[2] = 0
    assert dualsense.asked_motors(program) == (0, 0)  # how SDL stops it
    assert dualsense.asked_motors(b"\x02") is None


def test_a_vibration_is_told(kernel):
    report = bytearray(78)
    report[0:3], report[5] = (0x31, 0x02, 0x03), 200
    kernel.tell(6, bytes(report).ljust(4096, b"\0") + struct.pack("=HB", 78, 1))
    end = time.monotonic() + 2
    while not kernel.motors and time.monotonic() < end:
        time.sleep(0.005)
    assert kernel.motors == [(200 * 257, 0, None)]


def test_a_player_gets_the_kind_of_their_controller(monkeypatch):
    import virtual_input

    made = []

    class Pad:
        def __init__(self, *_):
            made.append(self)
            self.log = []

        def __getattr__(self, name):
            return lambda *args: self.log.append((name, *args))

    class Plain(Pad):
        pass

    monkeypatch.setattr(virtual_input, "DualSense", Pad)
    monkeypatch.setattr(virtual_input, "UinputPad", Plain)
    monkeypatch.setattr(virtual_input, "isinstance", lambda pad, kind: type(pad) is kind, raising=False)
    keys = virtual_input.VirtualInput()
    keys.dualsense_supported = lambda: True
    keys.gamepad_button("BTN_SOUTH", 1)
    keys.gamepad_plug(False)
    assert [type(pad) for pad in made] == [Plain]
    keys.gamepad_motion(1, (1, 2, 3), (4, 5, 6))
    assert made[0].log[-1] == ("close",) and type(made[1]) is Pad
    keys.gamepad_button("TOUCHPAD", 1)
    keys.gamepad_plug(True)
    assert len(made) == 2 and made[1].log[-1] == ("button", "TOUCHPAD", True)
    with pytest.raises(virtual_input.VirtualInputError):
        keys.gamepad_touch(2, True, 0, 0)
    keys.dualsense_supported = lambda: False  # no /dev/uhid: a plain one, without its motion
    keys.gamepad_plug(True, 1)
    keys.gamepad_motion(1, (1, 2, 3), (4, 5, 6), 1)
    assert [type(pad) for pad in made] == [Plain, Pad, Plain] and not made[2].log
