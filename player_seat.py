"""The mouse and keyboard of a player, for a game that has a seat of its own in jff.

jff's `seat NAME ...` moves a pointer and presses keys that only that game has, so the PC can be used
while somebody plays on a phone. Everything for one seat goes out in the order it came.
"""

import collections
import threading
import time
from pathlib import Path

from jff_ipc import JffError
from virtual_input import VirtualInput, parse_key

SEATS = tuple(f"player{n}" for n in range(1, 9))
X11_S = 5.0  # an X server that was started just now
IDLE_S = 30.0  # without input the thread ends
TYPED = {" ": "space", "\n": "Return", "\t": "Tab", "+": "plus"}


def free_seat(taken):
    return next((name for name in SEATS if name not in taken), None)


def x_display(jff, seat, wait=X11_S):
    """The `DISPLAY` for X11 programs on `seat`, once its server is there. None without X11. Blocking."""
    display = jff.request(f"seat {seat} x11").get("display")
    if not display:
        return None
    socket = Path("/tmp/.X11-unix") / f"X{display.lstrip(':')}"
    until = time.monotonic() + wait
    while not socket.exists() and time.monotonic() < until:
        time.sleep(0.05)
    return display


class SeatInput:
    """The input of one seat. The calls are those of `VirtualInput`, and none of them waits."""

    def __init__(self, jff, name):
        self._jff, self.name = jff, name
        self._todo = collections.deque()  # lists: a move that waits is added to
        self._ready = threading.Condition()
        self._running = False

    def _add(self, *words):
        with self._ready:
            last = self._todo[-1] if self._todo else None
            if last and words[0] == last[0] == "move":
                last[1:] = words[1:]
            elif last and words[0] == last[0] == "move-rel":
                last[1] += words[1]
                last[2] += words[2]
            else:
                self._todo.append(list(words))
            if not self._running:
                self._running = True
                threading.Thread(target=self._run, daemon=True).start()
            self._ready.notify()

    def _run(self):
        rest = [0.0, 0.0]  # less than a pixel, it waits for more
        while True:
            with self._ready:
                if not self._ready.wait_for(lambda: self._todo, IDLE_S):
                    self._running = False
                    return
                words = self._todo.popleft()
            if words[0] == "move-rel":
                rest = [words[1] + rest[0], words[2] + rest[1]]
                whole = [int(n) for n in rest]
                if not any(whole):
                    continue
                rest = [n - w for n, w in zip(rest, whole)]
                words[1:] = whole
            try:
                self._jff.request(f"seat {self.name} {' '.join(map(str, words))}")
            except JffError as err:
                if words[0] not in ("move", "move-rel"):
                    print(f"seat {self.name}: {words[0]}: {err}")

    def move(self, x, y):
        self._add("move", round(x), round(y))

    def mouse_move(self, dx, dy):
        self._add("move-rel", dx, dy)

    def scroll(self, direction, notches=1):
        for left in range(notches, 0, -100):  # jff takes at most 100 at once
            self._add("scroll", direction, min(left, 100))

    def key(self, name, down):
        code = VirtualInput._code(name, "KEY_")
        self._add("hold-key" if down else "release-key", f"code:{code}")

    def press_key(self, spec):
        mods, key = parse_key(spec)
        names = [*mods, key]
        for name in names:
            VirtualInput._code(name, "KEY_")  # all of them, before one is down
        for name in names:
            self.key(name, True)
        for name in reversed(names):
            self.key(name, False)

    def click(self, button, action="full"):
        code = f"code:{VirtualInput._code(button, 'BTN_')}"
        for word in {"full": ("press", "release")}.get(action, (action,)):
            self._add(word, code)

    def type_text(self, text):
        """The characters the PC's layout has, others are left out: a game has no clipboard of the PC."""
        for char in text:
            self._add("type-key", TYPED.get(char, char))


class PhoneInput:
    """Where the keys and buttons of one phone go: `pick()` says now, and what is held is let go
    where it was pressed."""

    def __init__(self, pick):
        self._pick = pick
        self._held = {}

    def _target(self, name, down):
        if down:
            self._held[name] = self._pick()
            return self._held[name]
        return self._held.pop(name, None) or self._pick()

    def key(self, name, down):
        self._target(name, down).key(name, down)

    def click(self, button, action="full"):
        if action == "full":
            self._pick().click(button, action)
        else:
            self._target(button, action == "press").click(button, action)
