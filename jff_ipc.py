"""Client for the jff compositor IPC (a line based protocol on a unix socket).

jff can't tell us where the pointer is, so `Jff` keeps track of it: every move goes through
`move_cursor`, whose reply says where the pointer really ended up, and clicks seen on a
`watch clicks` connection resync it when something else moved the pointer.
"""

import json
import os
import socket
import threading
import time
from glob import glob


class JffError(Exception):
    pass


def socket_path():
    """$JFF_SOCKET, else the first live jff.*.sock in $XDG_RUNTIME_DIR."""
    path = os.environ.get("JFF_SOCKET")
    if path:
        return path
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    for candidate in sorted(glob(os.path.join(runtime, "jff.*.sock"))):
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(candidate)
            return candidate
        except OSError:
            continue
        finally:
            probe.close()
    raise JffError("no running jff found (is $JFF_SOCKET or $XDG_RUNTIME_DIR set?)")


def _read_line(conn):
    data = b""
    while not data.endswith(b"\n"):
        chunk = conn.recv(65536)
        if not chunk:
            break
        data += chunk
    return data.decode()


class Jff:
    def __init__(self, path=None):
        self._path = path
        self._lock = threading.Lock()
        self._cursor = None
        self._watching = False
        # whether jff's `window-thumbnail` knows `own` (None: not found out yet)
        self._thumb_own = None

    def request(self, line):
        """Send one command line and return the reply, raising JffError on failure."""
        if len(line.encode()) > 4096:
            raise JffError("request too long")
        try:
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(5)
            with conn:
                conn.connect(self._path or socket_path())
                conn.sendall(line.encode() + b"\n")
                conn.shutdown(socket.SHUT_WR)
                reply = _read_line(conn)
        except OSError as err:
            raise JffError(f"cannot talk to jff: {err}") from err
        # spawn commands may answer with nothing worth parsing
        if not reply.strip():
            return {"ok": True}
        try:
            reply = json.loads(reply)
        except json.JSONDecodeError as err:
            raise JffError(f"bad reply from jff: {reply!r}") from err
        if not reply.get("ok"):
            raise JffError(reply.get("error", "unknown error"))
        return reply

    # windows (jff calls them windows: `windows` replies {"windows": [...]}, `focused` {"window": {...}})

    def windows(self):
        return self.request("windows")["windows"]

    views = windows  # the name the callers in jfremote.py use

    def focused(self):
        """The focused window, or None when nothing has the keyboard."""
        try:
            return self.request("focused").get("window")
        except JffError:
            return None

    def focus(self, view_id):
        self.request(f"focus {int(view_id)}")

    def close(self, view_id=None):
        self.request("close" if view_id is None else f"close {int(view_id)}")

    def fullscreen(self, view_id=None):
        self.request("fullscreen" if view_id is None else f"fullscreen {int(view_id)}")

    def unminimize(self, view_id):
        self.request(f"unminimize {int(view_id)}")

    def window_thumbnail(self, view_id, max_w, max_h):
        """A picture of a window that fits max_w x max_h (never enlarged): the path of the PNG jff wrote.

        `own` asks for the window alone: without it a window in a container is pictured as the
        whole container, so three windows of one tabbed container all showed the tab in front.
        A jff without `own` is asked the old way (and remembered to be old).
        """
        line = f"window-thumbnail {int(view_id)} {int(max_w)} {int(max_h)}"
        if self._thumb_own is not False:
            try:
                reply = self.request(line + " own")
                self._thumb_own = True
                return reply["path"]
            except JffError as err:
                old_jff = "optionally MAXW MAXH" in str(err) and "own" not in str(err)
                if self._thumb_own or not old_jff:
                    raise
                self._thumb_own = False
        return self.request(line)["path"]

    def toggle_overview(self):
        """Open or close the overview. Returns whether it is open afterwards (jff can decline)."""
        return self.request("toggle-overview").get("open", False)

    def spawn_sh(self, line):
        self.request(f"spawn-sh {line}")

    # pointer

    def outputs(self):
        """Monitors, read from the snapshot a `watch outputs` connection starts with."""
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(5)
        try:
            with conn:
                conn.connect(self._path or socket_path())
                conn.sendall(b"watch outputs\n")
                snapshot = json.loads(_read_line(conn))
        except (OSError, json.JSONDecodeError) as err:
            raise JffError(f"cannot read the monitors: {err}") from err
        return snapshot.get("outputs", [])

    def move_cursor(self, x, y):
        """Move the pointer to (x, y) in the shared space, return where it ended up."""
        reply = self.request(f"move-cursor {int(round(x))} {int(round(y))}")
        with self._lock:
            self._cursor = (reply["x"], reply["y"])
        return self._cursor

    def cursor_known(self):
        """The tracked pointer position, or None before the first move. Never talks to jff."""
        with self._lock:
            return self._cursor

    def output_enable(self, op, name):
        """`output on|off|toggle NAME`: take a monitor out of jff or bring it back.

        Lasts until jff reloads its config. Returns {"ok": true, "name": "DP-1", "enabled": false};
        jff refuses (JffError) to switch off the only monitor that is lit.
        """
        if op not in ("on", "off", "toggle"):
            raise JffError(f"unknown monitor operation {op!r}")
        if not name or any(c.isspace() for c in name):
            raise JffError(f"bad monitor name {name!r}")
        return self.request(f"output {op} {name}")

    def scroll(self, direction, n=1):
        """Turn the mouse wheel `n` notches `up`, `down`, `left` or `right` where the pointer is."""
        if direction not in ("up", "down", "left", "right"):
            raise JffError(f"unknown scroll direction {direction!r}")
        return self.request(f"scroll {direction} {max(1, min(int(n), 100))}")

    # held input: a window drag is "hold the modifier, hold the left button, move the pointer"

    @staticmethod
    def _word(value):
        value = str(value)
        if not value or any(c.isspace() for c in value):
            raise JffError(f"bad key or button name {value!r}")
        return value

    def hold_key(self, key, ms=None):
        """Press `key` and keep it down (until `release_key`), or release it by itself after `ms`."""
        self.request(f"hold-key {self._word(key)}" + (f" {int(ms)}" if ms else ""))

    def release_key(self, key=None):
        """Let go of `key`, of every held key without a name."""
        self.request("release-key" + (f" {self._word(key)}" if key else ""))

    def click_hold(self, button="left", ms=None):
        """Press a mouse button and keep it down (until `click_release`)."""
        self.request(f"click-hold {self._word(button)}" + (f" {int(ms)}" if ms else ""))

    def click_release(self, button=None):
        """Let go of a held mouse button, of every held button without a name."""
        self.request("click-release" + (f" {self._word(button)}" if button else ""))

    def cursor_size(self):
        """The mouse cursor's size: {"size": 32, "theme": "default", "overridden": false}."""
        return self.request("cursor-size get")

    def set_cursor_size(self, size):
        """Draw the cursor `size` px big (1 to 512) until `reset_cursor_size` or a config reload.

        A size that is already in use costs jff nothing, so this can be called again and again.
        """
        return self.request(f"cursor-size set {max(1, min(int(size), 512))}")

    def reset_cursor_size(self):
        """Back to the size in the jff config file."""
        return self.request("cursor-size reset")

    def click(self, button):
        """Press and release "left" or "right" where the pointer is."""
        reply = self.request(f"click {button}")
        with self._lock:
            self._cursor = (reply["x"], reply["y"])

    def cursor_position(self):
        """Where the pointer is. The first time that means the middle of the first monitor."""
        with self._lock:
            if self._cursor is not None:
                return self._cursor
        outputs = self.outputs()
        if not outputs:
            raise JffError("no monitor to put the pointer on")
        first = outputs[0]
        return self.move_cursor(
            first["x"] + first["width"] / 2, first["y"] + first["height"] / 2
        )

    def move_relative(self, dx, dy):
        x, y = self.cursor_position()
        return self.move_cursor(x + dx, y + dy)

    def follow_clicks(self):
        """Resync the tracked position on every click, in a background thread."""
        if self._watching:
            return
        self._watching = True
        threading.Thread(target=self._watch_clicks, daemon=True).start()

    def _watch_clicks(self):
        while True:
            try:
                conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                conn.connect(self._path or socket_path())
                conn.sendall(b"watch clicks\n")
                with conn, conn.makefile("r") as lines:
                    for line in lines:
                        event = json.loads(line)
                        if event.get("event") == "click":
                            with self._lock:
                                self._cursor = (event["x"], event["y"])
            except (OSError, JffError, ValueError, KeyError):
                pass
            # jff is gone or dropped us: wait, then take a fresh snapshot
            time.sleep(2)
