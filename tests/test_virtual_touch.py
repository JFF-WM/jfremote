"""Tests: the phone's fingers as a virtual touchscreen (virtual_touch), against a small fake jff."""

import socket
import struct
import sys
import tempfile
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import virtual_touch as vt  # noqa: E402

RECT = (100, 50, 201, 101)
NAMES = {1: "down", 2: "up", 3: "motion", 4: "frame", 5: "cancel"}


class FakeJff(threading.Thread):
    """Speaks enough of the wire protocol to take one touchscreen, and keeps what it was sent."""

    def __init__(self, path, manager=True):
        super().__init__(daemon=True)
        self.manager = manager
        self.got = []
        self.gone = threading.Event()
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(path))
        self.listener.listen()
        self.start()

    def run(self):
        self.conn, _ = self.listener.accept()
        touch, buf = None, b""
        while True:
            try:
                chunk = self.conn.recv(4096)
            except OSError:
                chunk = b""
            if not chunk:
                self.gone.set()
                return
            buf += chunk
            while len(buf) >= 8 and len(buf) >= struct.unpack_from("<I", buf, 4)[0] >> 16:
                obj, word = struct.unpack_from("<II", buf)
                body, buf = buf[8 : word >> 16], buf[word >> 16 :]
                opcode = word & 0xFFFF
                if (obj, opcode) == (1, 1):
                    for name, interface in ((1, "wl_seat"), (7, vt.MANAGER)):
                        if interface != vt.MANAGER or self.manager:
                            data = struct.pack("<I", name) + vt._string(interface)
                            self.conn.sendall(vt._message(2, 0, data + struct.pack("<I", 1)))
                elif (obj, opcode) == (1, 0):
                    callback = struct.unpack("<I", body)[0]
                    self.conn.sendall(vt._message(callback, 0, b"\0" * 4))
                elif obj == 4 and opcode == 1:
                    seat, touch = struct.unpack("<II", body)
                    assert seat == 0
                elif obj == touch and touch is not None:
                    self.take(opcode, body)

    def take(self, opcode, body):
        name = NAMES[opcode]
        if name in ("down", "motion"):
            _, finger, x, y = struct.unpack("<Iiii", body)
            self.got.append((name, finger, x / 256, y / 256))
        elif name == "up":
            self.got.append((name, struct.unpack("<Ii", body)[1]))
        else:
            self.got.append((name,))


@pytest.fixture
def folder():
    # not tmp_path: the path of a unix socket has to be short
    with tempfile.TemporaryDirectory(dir="/tmp") as path:
        yield Path(path)


@pytest.fixture
def session(folder):
    jff = FakeJff(folder / "wl")
    s = vt.TouchSession(lambda: vt.Touchscreen(str(folder / "wl")))
    s.open()
    yield s, jff
    s.close()


def sent(s, jff):
    if s._screen is not None:
        s._screen.close()
    assert jff.gone.wait(2)
    return jff.got


def test_two_fingers_land_move_and_lift_in_frames(session):
    s, jff = session
    s.apply(3, 0, [("down", 0, 0.0, 0.0), ("down", 1, 1.0, 1.0)], RECT)
    s.apply(3, 8, [("move", 0, 0.5, 0.5)])
    s.apply(3, 16, [("up", 0, 0.5, 0.5), ("up", 1, 1.0, 0.0)])
    assert sent(s, jff) == [
        ("down", 0, 100, 50),
        ("down", 1, 300, 150),
        ("frame",),
        ("motion", 0, 200, 100),
        ("frame",),
        ("up", 0),
        ("motion", 1, 300, 50),
        ("up", 1),
        ("frame",),
    ]


def test_the_window_place_is_kept_until_the_last_finger_lifts(session):
    s, _ = session
    down = [("down", 0, 0.5, 0.5)]
    assert s.needs_rect(3, down)
    s.apply(3, 0, down, RECT)
    assert not s.needs_rect(3, [("move", 0, 0.6, 0.6)])
    assert not s.needs_rect(3, [("down", 1, 0.6, 0.6)])
    s.apply(3, 1, [("up", 0, 0.5, 0.5)])
    assert s.needs_rect(3, down)


def test_fingers_jff_does_not_know_are_never_sent(session):
    s, jff = session
    s.apply(3, 0, [("move", 5, 0.1, 0.1), ("up", 5, 0.1, 0.1)])
    s.apply(3, 0, [("down", 0, 0.0, 0.0)], RECT)
    s.apply(3, 1, [("down", 0, 0.5, 0.5)])
    s.apply(9, 2, [("move", 0, 0.5, 0.5)])
    assert sent(s, jff) == [("down", 0, 100, 50), ("frame",)]


def test_another_window_or_a_cancel_drops_the_fingers(session):
    s, jff = session
    s.apply(3, 0, [("down", 0, 0.0, 0.0)], RECT)
    s.apply(4, 1, [("down", 0, 0.0, 0.0)], (0, 0, 11, 11))
    s.cancel()
    s.cancel()
    assert [e[0] for e in sent(s, jff)] == ["down", "frame", "cancel", "down", "frame", "cancel"]


def test_the_clock_follows_the_phone_and_never_runs_back(session, monkeypatch):
    s, _ = session
    now = iter([1000, 1030, 1020, 1400])
    monkeypatch.setattr(vt, "now_ms", lambda: next(now))
    # 10 ms apart on the phone, the second one late on the network
    assert [s._time(500, True), s._time(510, False), s._time(520, False)] == [1000, 1010, 1020]
    assert s._time(400, False) == 1020


def test_jff_going_away_is_an_error_and_a_new_touch_connects_again(session):
    s, jff = session
    s.apply(3, 0, [("down", 0, 0.0, 0.0)], RECT)
    jff.conn.shutdown(socket.SHUT_RDWR)
    with pytest.raises(vt.TouchError):
        s.apply(3, 1, [("move", 0, 0.5, 0.5)])
    assert not s.ready()
    s.apply(3, 2, [("up", 0, 0.5, 0.5)])  # nothing to lift, no error
    assert s.needs_rect(3, [("down", 0, 0.5, 0.5)])


def test_support_is_what_jff_offers(folder):
    FakeJff(folder / "new")
    FakeJff(folder / "old", manager=False)
    assert vt.supported(str(folder / "new"))
    assert not vt.supported(str(folder / "old"))
    assert not vt.supported(str(folder / "none"))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [["down", 0, 0.5]],
        [["hold", 0, 0.5, 0.5]],
        [["down", True, 0.5, 0.5]],
        [["down", -1, 0.5, 0.5]],
        [["down", 0, "x", 0.5]],
        [["down", 0, float("nan"), 0.5]],
        [["up", 0, 0, 0]] * 41,
    ],
)
def test_bad_changes_are_refused(bad):
    with pytest.raises(ValueError):
        vt.parse_changes(bad)


def test_positions_stay_on_the_window():
    assert vt.parse_changes([["down", 0, -3, 7]]) == [("down", 0, 0.0, 1.0)]
