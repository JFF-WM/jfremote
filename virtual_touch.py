"""Fingers on the PC's screen, through jff's ext_virtual_touch_v1.

A small Wayland client in plain Python: it binds the manager, makes one virtual touchscreen and
sends fingers to it. Every phone gets a connection of its own, because a Wayland protocol error
ends the whole connection, and because jff lifts the fingers of a client that goes away.
"""

import math
import os
import select
import struct
import time

from jff_ipc import connect_unix

MANAGER = "ext_virtual_touch_manager_v1"
MAX_FINGERS = 10
MAX_CHANGES = 40  # in one message
TIMEOUT = 2.0

DISPLAY, REGISTRY = 1, 2
DESTROY, DOWN, UP, MOTION, FRAME, CANCEL = range(6)


class TouchError(Exception):
    pass


def now_ms():
    return time.monotonic_ns() // 1_000_000


def _message(obj, opcode, payload=b""):
    return struct.pack("<II", obj, (8 + len(payload)) << 16 | opcode) + payload


def _string(text):
    raw = text.encode() + b"\0"
    return struct.pack("<I", len(raw)) + raw + b"\0" * (-len(raw) % 4)


def _fixed(value):
    return max(-(2**31), min(2**31 - 1, round(value * 256)))


def display_path():
    name = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", name)


class Touchscreen:
    """One connection to jff with one virtual touchscreen on it. Raises TouchError."""

    def __init__(self, path=None):
        self._rx = b""
        self._globals = {}
        self._synced = set()
        self._finished = False
        self._touch = None
        try:
            self._sock = connect_unix(path or display_path(), timeout=TIMEOUT)
        except OSError as err:
            raise TouchError(f"cannot reach jff's Wayland socket: {err}") from err
        try:
            self._sock.sendall(_message(DISPLAY, 1, struct.pack("<I", REGISTRY)))
            self._roundtrip(3)
            if MANAGER not in self._globals:
                raise TouchError("this jff has no ext_virtual_touch_v1: update it")
            manager, touch = 4, 5
            bind = (
                struct.pack("<I", self._globals[MANAGER])
                + _string(MANAGER)
                + struct.pack("<II", 1, manager)
            )
            self._sock.sendall(
                _message(REGISTRY, 0, bind)
                + _message(manager, 1, struct.pack("<II", 0, touch))
            )
            self._touch = touch
            self._roundtrip(6)
        except OSError as err:
            self.close()
            raise TouchError(f"cannot talk to jff: {err}") from err
        except TouchError:
            self.close()
            raise

    def _roundtrip(self, callback):
        self._sock.sendall(_message(DISPLAY, 0, struct.pack("<I", callback)))
        deadline = time.monotonic() + TIMEOUT
        while callback not in self._synced:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TouchError("jff did not answer")
            self._read(left)

    def _read(self, timeout=0):
        """Take in what jff sent, waiting at most `timeout` for it to start."""
        while select.select([self._sock], [], [], timeout)[0]:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise TouchError("jff closed the connection")
            self._rx += chunk
            self._parse()
            timeout = 0

    def _parse(self):
        while len(self._rx) >= 8:
            obj, word = struct.unpack_from("<II", self._rx)
            size, opcode = word >> 16, word & 0xFFFF
            if size < 8:
                raise TouchError("bad message from jff")
            if len(self._rx) < size:
                return
            body, self._rx = self._rx[8:size], self._rx[size:]
            if obj == DISPLAY and opcode == 0:
                code, length = struct.unpack_from("<II", body, 4)
                text = body[12 : 12 + length - 1].decode(errors="replace")
                raise TouchError(f"jff refused the touch: {text} ({code})")
            if obj == REGISTRY and opcode == 0:
                name, length = struct.unpack_from("<II", body)
                self._globals[body[8 : 8 + length - 1].decode()] = name
            elif obj == self._touch and opcode == 0:
                self._finished = True
            elif obj not in (DISPLAY, REGISTRY):
                self._synced.add(obj)

    def _send(self, data):
        try:
            self._read()  # an error of the last frame, or outputs that came and went
            if self._finished:
                raise TouchError("jff ended the virtual touchscreen")
            self._sock.sendall(data)
        except OSError as err:
            raise TouchError(f"cannot talk to jff: {err}") from err

    def frame(self, time_ms, changes):
        """`changes`: ("down" | "move", finger, x, y) or ("up", finger), positions on the desktop."""
        time_ms &= 0xFFFFFFFF
        data = b""
        for phase, finger, *at in changes:
            if phase == "up":
                data += _message(self._touch, UP, struct.pack("<Ii", time_ms, finger))
            else:
                x, y = at
                data += _message(
                    self._touch,
                    DOWN if phase == "down" else MOTION,
                    struct.pack("<Iiii", time_ms, finger, _fixed(x), _fixed(y)),
                )
        self._send(data + _message(self._touch, FRAME))

    def cancel(self):
        self._send(_message(self._touch, CANCEL))

    def close(self):
        """jff cancels the fingers that are still down when the connection ends."""
        try:
            self._sock.close()
        except OSError:
            pass


def supported(path=None):
    """Whether jff offers virtual touchscreens (blocking: run it in a thread)."""
    try:
        Touchscreen(path).close()
        return True
    except TouchError:
        return False


def parse_changes(changes):
    """The phone's list of [phase, finger, fx, fy], checked. ValueError when it is not one."""
    if not isinstance(changes, list) or len(changes) > MAX_CHANGES:
        raise ValueError("a short list of finger changes expected")
    parsed = []
    for change in changes:
        if not isinstance(change, list) or len(change) != 4:
            raise ValueError("[phase, finger, x, y] expected")
        phase, finger, fx, fy = change
        if phase not in ("down", "move", "up"):
            raise ValueError("phase must be down, move or up")
        if type(finger) is not int or not 0 <= finger < 2**31:
            raise ValueError("bad finger number")
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (fx, fy)):
            raise ValueError("numbers expected")
        parsed.append((phase, finger, min(1.0, max(0.0, fx)), min(1.0, max(0.0, fy))))
    return parsed


class TouchSession:
    """The fingers of one phone.

    The window's place is looked up when the first finger lands and kept until the last one lifts:
    a finger that drags a window by its title bar would otherwise move the ground it stands on.
    """

    def __init__(self, open_screen=Touchscreen):
        self._open = open_screen
        self._screen = None
        self._window = None
        self._rect = None
        self._down = {}  # finger -> its last (fx, fy)
        self._offset = 0  # from the phone's clock to this one
        self._last_time = 0

    def needs_rect(self, window, changes):
        """Whether `apply` starts a new touch, and so wants the window's place."""
        return any(change[0] == "down" for change in changes) and (
            not self._down or window != self._window
        )

    def ready(self):
        return self._screen is not None

    def open(self):
        """Connect to jff (blocking: run it in a thread)."""
        if self._screen is None:
            self._screen = self._open()

    def _time(self, phone_ms, first):
        """The phone's event time on this PC's clock. The network's jitter stays out of it, or
        a fling would get a random speed."""
        now = now_ms()
        offset = now - phone_ms
        self._offset = offset if first else min(self._offset, offset)
        self._last_time = max(self._last_time, phone_ms + self._offset)
        return self._last_time

    def apply(self, window, phone_ms, changes, rect=None):
        """Send one frame. `rect` is (x, y, width, height), needed when `needs_rect` says so."""
        first = self.needs_rect(window, changes)
        if first:
            if rect is None:
                raise TouchError("the window is gone")
            self.cancel()
            self._window, self._rect = window, rect
        elif window != self._window:
            return
        if self._screen is None:
            return
        out = []
        for phase, finger, fx, fy in changes:
            known = finger in self._down
            # fingers jff does not know (a touch from before a reconnect) are left out: a wrong
            # number is an error that ends the connection
            if phase == "down" and (known or len(self._down) >= MAX_FINGERS):
                continue
            if phase != "down" and not known:
                continue
            if phase == "up":
                if self._down.pop(finger) != (fx, fy):
                    out.append(("move", finger, *self._place(fx, fy)))
                out.append(("up", finger))
            else:
                self._down[finger] = (fx, fy)
                out.append((phase, finger, *self._place(fx, fy)))
        if not out:
            return
        try:
            self._screen.frame(self._time(phone_ms, first), out)
        except TouchError:
            self.close()
            raise

    def _place(self, fx, fy):
        x, y, w, h = self._rect
        return x + fx * (w - 1), y + fy * (h - 1)

    def cancel(self):
        """The fingers are gone without a lift: nothing is clicked."""
        if self._down and self._screen is not None:
            try:
                self._screen.cancel()
            except TouchError:
                self.close()
        self._down.clear()

    def close(self):
        screen, self._screen = self._screen, None
        self._down.clear()
        if screen is not None:
            screen.close()
