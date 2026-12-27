"""Client for the jff compositor IPC (a line based protocol on a unix socket).

Pointer moves go over one long-lived `pointer-stream` connection: `move-cursor-rel DX DY` lines
that jff does not answer, so a move costs one small write (no connect, no reply, and jff adds up
the moves that arrive together). Where the pointer is comes from `cursor-position` asked on the
same connection, so its answer also proves jff handled every move sent before it.

A jff without `pointer-stream` still works the old way: one request per move, and `Jff` keeps
track of the pointer itself (every move's reply says where it ended up, and clicks seen on a
`watch clicks` connection resync it when something else moved the pointer).
"""

import json
import os
import socket
import struct
import threading
import time
from glob import glob


class JffError(Exception):
    pass


class UntrustedPeerError(PermissionError):
    """The process behind a unix socket is not run by this user.

    An `OSError` on purpose: every place that already treats "cannot connect" as a failure
    (retry, give up, `JffError("cannot talk to jff")`) treats this the same way.
    """


def verify_peer(sock, what="jff"):
    """Raise `UntrustedPeerError` unless the process on the other end of `sock` runs as this user.

    The kernel reports who listens on a connected unix socket (`SO_PEERCRED`), which a file name
    cannot fake. Without this, whoever can create a file where a socket is looked for
    (`/tmp` when `$XDG_RUNTIME_DIR` is unset, which jff itself falls back to) could pose as jff and
    be handed what the phone sends: pointer moves, window lists, stream requests, phone details.
    jff's own socket is mode 0600, so a genuine jff always passes.
    """
    try:
        raw = sock.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        _pid, uid, _gid = struct.unpack("3i", raw)
    except (AttributeError, OSError, struct.error) as err:
        # not knowing who is there is not a reason to trust it
        raise UntrustedPeerError(
            f"cannot tell who runs the {what} socket: {err}"
        ) from err
    if uid != os.geteuid():
        raise UntrustedPeerError(
            f"the {what} socket is run by user {uid}, not by this user ({os.geteuid()}): refusing to use it"
        )


def connect_unix(path, timeout=None, what="jff"):
    """A connected unix stream socket to `path`, its peer checked with `verify_peer` before use."""
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        if timeout is not None:
            conn.settimeout(timeout)
        conn.connect(path)
        verify_peer(conn, what)
    except BaseException:
        conn.close()
        raise
    return conn


def socket_path():
    """$JFF_SOCKET, else the first live jff.*.sock of this user in $XDG_RUNTIME_DIR.

    Like jff, jfremote falls back to /tmp when $XDG_RUNTIME_DIR is unset. Every candidate is
    connected to and its peer checked (`verify_peer`), so a socket somebody else left there is
    skipped rather than used.
    """
    path = os.environ.get("JFF_SOCKET")
    if path:
        return path
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    skipped = []
    for candidate in sorted(glob(os.path.join(runtime, "jff.*.sock"))):
        try:
            connect_unix(candidate).close()
            return candidate
        except UntrustedPeerError as err:
            skipped.append(f"{candidate}: {err}")
        except OSError:
            continue
    if skipped:
        raise JffError(
            "only sockets of other users found, not using them: " + "; ".join(skipped)
        )
    raise JffError("no running jff found (is $JFF_SOCKET or $XDG_RUNTIME_DIR set?)")


class _NoStream(Exception):
    """jff does not know `pointer-stream` (it is older than the command)."""


class _PointerStream:
    """One `pointer-stream` connection. Not thread safe: `Jff` holds a lock around it."""

    def __init__(self, path):
        self._buf = b""
        self._conn = connect_unix(path, timeout=5)
        try:
            self._conn.sendall(b"pointer-stream\n")
            ack = self._read_line()
        except OSError:
            self.close()
            raise
        try:
            reply = json.loads(ack)
        except json.JSONDecodeError:
            reply = {}
        if not reply.get("ok"):
            self.close()
            # an old jff says what it does not know and hangs up
            raise _NoStream(ack.strip() or "no answer")

    def close(self):
        try:
            self._conn.close()
        except OSError:
            pass

    def _read_line(self):
        while b"\n" not in self._buf:
            chunk = self._conn.recv(4096)
            if not chunk:
                raise OSError("jff closed the pointer stream")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line.decode()

    def send(self, line):
        self._conn.sendall(line.encode() + b"\n")

    def position(self):
        """Ask where the pointer is: the answer comes after every move sent before."""
        self.send("cursor-position")
        while True:
            reply = json.loads(self._read_line())
            if reply.get("ok") and "x" in reply:
                return reply["x"], reply["y"]
            if 'unknown command "cursor-position"' in str(reply.get("error", "")):
                # a jff with `pointer-stream` but without `cursor-position`: update it
                self.close()
                raise _NoStream(reply["error"])
            # an error line for an earlier request: nothing to do about it here

    def ping(self):
        """Round trip to jff: its answer comes after every move sent before it."""
        self.send("ping")
        while True:
            reply = json.loads(self._read_line())
            if reply.get("ok") and reply.get("pong"):
                return
            if 'unknown command "ping"' in str(reply.get("error", "")):
                raise JffError("this jff has no `ping` yet: update it")
            # an error line for an earlier request: nothing to do about it here


def _read_line(conn):
    data = b""
    while not data.endswith(b"\n"):
        chunk = conn.recv(65536)
        if not chunk:
            break
        data += chunk
    return data.decode()


def create_output(jff, width, height, fps=60, hdr=0):
    """Make a virtual monitor of `fps` frames a second, with a peak of `hdr` cd/m² an HDR one. An older
    jff knows neither and makes a plain one of 60. Gives jff's reply."""
    size = f"output create {width}x{height}"
    rate = f" fps={fps}" if fps > 60 else ""
    light = f" hdr={hdr}" if hdr else ""
    for more in dict.fromkeys((rate + light, light)):
        if more:
            try:
                return jff.request(size + more)
            except JffError as err:
                print(f"virtual monitor: {err}")
    return jff.request(size)


class WindowStreamConn:
    """One `window-stream` session (`output-stream` with `output`, a monitor) over its own jff connection (framed access units).

    jff stops the stream when this connection closes, so the stream cannot outlive jfremote or the
    phone that asked for it. Each frame is `[u32 len][u32 flags][u16 w][u16 h][u64 pts_us]` (big
    endian) followed by `len` bytes of video; flag 1 is a keyframe, flag 2 end of stream.

    `video` is what the client can decode, the best first (`av1`, `hevc`, `h264`). `self.video` is what
    jff made of it: Annex-B H.264 or H.265, or AV1 OBUs. `hdr`: it can show HDR, `self.hdr` is whether
    it gets that (PQ in BT.2020), only from an HDR monitor.
    """

    HEADER = 20

    def __init__(
        self,
        view_id,
        fps=60,
        bitrate_kbps=8000,
        max_size=None,
        codec="auto",
        path=None,
        output=None,
        video=(),
        hdr=False,
    ):
        words = [
            *(
                ["output-stream", output, "cursor=off"]
                if output
                else ["window-stream", str(int(view_id))]
            ),
            "format=framed",
            f"fps={int(fps)}",
            f"bitrate={int(bitrate_kbps)}",
            f"codec={codec}",
        ]
        if max_size:
            words.append(f"max={int(max_size[0])}x{int(max_size[1])}")
        wanted = [f"video={','.join(video)}"] if video else []
        if hdr:
            wanted.append("hdr=on")
        while True:
            try:
                self._start(words + wanted, path)
                break
            except JffError as err:
                if not wanted or "unknown stream option" not in str(err):
                    raise
                wanted.pop()  # an older jff
        self.video = self.info.get("video") or "h264"
        self.hdr = self.info.get("hdr") is True

    def _start(self, words, path):
        self._buf = b""
        self._conn = None
        try:
            # starting the encoder can take a moment
            self._conn = connect_unix(path or socket_path(), timeout=10)
            # no shutdown(SHUT_WR): jff reads EOF as "the client left" and stops the stream
            self._conn.sendall(" ".join(words).encode() + b"\n")
            line = self._read_line()
        except OSError as err:
            self.close()
            raise JffError(f"cannot talk to jff: {err}") from err
        try:
            self.info = json.loads(line)
        except json.JSONDecodeError as err:
            self.close()
            raise JffError(f"bad reply from jff: {line!r}") from err
        if not self.info.get("ok"):
            self.close()
            raise JffError(self.info.get("error", "window-stream failed"))
        self._conn.settimeout(None)

    def _read_line(self):
        while b"\n" not in self._buf:
            chunk = self._conn.recv(65536)
            if not chunk:
                raise OSError("jff closed the connection")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line.decode()

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self._conn.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise OSError("jff closed the stream")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def read_frame(self):
        """The next frame as `(header + payload bytes, flags)`; blocking, run it in a thread."""
        header = self._read_exact(self.HEADER)
        length = int.from_bytes(header[0:4], "big")
        flags = int.from_bytes(header[4:8], "big")
        if length > 16 * 1024 * 1024:
            raise OSError("absurd frame length from jff")
        return header + self._read_exact(length), flags

    def request_keyframe(self):
        """Ask jff for a keyframe now. An older jff ignores it."""
        try:
            self._conn.sendall(b"idr\n")
        except (OSError, AttributeError):
            pass  # the stream is over, read_frame tells

    def set_bitrate(self, kbps):
        """Encode at `kbps` from the next frame on, when `info` has `live_bitrate`."""
        try:
            self._conn.sendall(f"bitrate {int(kbps)}\n".encode())
        except (OSError, AttributeError):
            pass

    def close(self):
        if self._conn is None:  # the connection was refused before it existed
            return
        try:
            self._conn.shutdown(
                socket.SHUT_RDWR
            )  # also wakes a thread blocked in read_frame
        except OSError:
            pass
        try:
            self._conn.close()
        except OSError:
            pass


class CastConn:
    """One `phone-cast` session: the phone's screen as a window on the PC.

    The direction of `WindowStreamConn` reversed. After jff's JSON reply the connection carries
    the phone's frames to jff (`[u32 len][u32 flags][u16 w][u16 h][u64 pts_us]` + Annex-B, copied
    unchanged, nothing is decoded or re-framed here) and `idr` lines back ("send a keyframe").
    jff closes the connection when the window is closed or the cast fails, and closes the window
    when this connection closes.
    """

    def __init__(self, title="Phone", fullscreen=False, path=None):
        # the title goes into a one line request: no control characters, no line breaks
        title = "".join(c for c in str(title) if c.isprintable())[:60].strip() or "Phone"
        words = ["phone-cast"]
        if fullscreen:
            words.append("fullscreen")
        words.append("title=" + title)
        self._buf = b""
        self._conn = None
        try:
            self._conn = connect_unix(path or socket_path(), timeout=10)
            self._conn.sendall(" ".join(words).encode() + b"\n")
            line = self._read_line()
        except OSError as err:
            self.close()
            raise JffError(f"cannot talk to jff: {err}") from err
        try:
            self.info = json.loads(line)
        except json.JSONDecodeError as err:
            self.close()
            raise JffError(f"bad reply from jff: {line!r}") from err
        if not self.info.get("ok"):
            self.close()
            raise JffError(self.info.get("error", "phone-cast failed"))
        self._conn.settimeout(None)

    def _read_line(self):
        while b"\n" not in self._buf:
            chunk = self._conn.recv(4096)
            if not chunk:
                raise OSError("jff closed the connection")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line.decode(errors="replace")

    def read_line(self):
        """The next line jff sent (`idr`); blocking, run it in a thread. OSError when jff hung up."""
        return self._read_line()

    def write(self, data):
        """Pass bytes of the phone's stream on to jff (blocking, run it in a thread)."""
        self._conn.sendall(data)

    def close(self):
        if self._conn is None:
            return
        try:
            self._conn.shutdown(socket.SHUT_RDWR)  # also wakes a thread blocked in read_line
        except OSError:
            pass
        try:
            self._conn.close()
        except OSError:
            pass


class Jff:
    def __init__(self, path=None):
        self._path = path
        self._lock = threading.Lock()
        self._cursor = None
        self._watching = False
        # whether jff's `window-thumbnail` knows `own` (None: not found out yet)
        self._thumb_own = None
        # the pointer stream: None until the first move, `_stream_ok` goes False for a jff without it
        self._stream = None
        self._stream_ok = True
        self._stream_lock = threading.Lock()
        # lag diagnosis: on_timing(kind, lock_wait_ms, call_ms) after every call on the pointer stream
        self.on_timing = None

    def _stream_call(self, fn, kind="move"):
        """Run `fn(stream)` on the pointer stream and return `(result,)`, None without a stream.

        A stream that broke (jff restarted) is opened again once before giving up.
        """
        if not self._stream_ok:
            return None
        asked = time.monotonic()
        with self._stream_lock:
            got_lock = time.monotonic()
            for attempt in (1, 2):
                try:
                    if self._stream is None:
                        self._stream = _PointerStream(self._path or socket_path())
                    result = (fn(self._stream),)
                    if self.on_timing is not None:
                        done = time.monotonic()
                        self.on_timing(
                            kind, (got_lock - asked) * 1000, (done - got_lock) * 1000
                        )
                    return result
                except _NoStream:
                    if self._stream is not None:
                        self._stream.close()
                    self._stream = None
                    self._stream_ok = False
                    return None
                except (OSError, ValueError) as err:
                    if self._stream is not None:
                        self._stream.close()
                        self._stream = None
                    if attempt == 2:
                        raise JffError(f"cannot talk to jff: {err}") from err

    def request(self, line):
        """Send one command line and return the reply, raising JffError on failure."""
        if len(line.encode()) > 4096:
            raise JffError("request too long")
        try:
            with connect_unix(self._path or socket_path(), timeout=5) as conn:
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

    def toggle_freeze(self, view_id):
        """Freeze the app behind a window, or thaw it. Returns the reply (`frozen`, `method`)."""
        return self.request(f"toggle-freeze {int(view_id)}")

    def unminimize(self, view_id):
        self.request(f"unminimize {int(view_id)}")

    def window_thumbnail(self, view_id, max_w, max_h, whole_container_ok=True):
        """A picture of a window that fits max_w x max_h (never enlarged): the path of the PNG jff wrote.

        `own` asks for the window alone: without it a window in a container is pictured as the
        whole container, so three windows of one tabbed container all showed the tab in front.
        A jff without `own` is asked the old way (and remembered to be old), unless
        `whole_container_ok` is false: that jff would show every member of the container.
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
        if not whole_container_ok:
            raise JffError(
                "this jff cannot picture a window alone (update it), and private_apps is set"
            )
        return self.request(line)["path"]

    def toggle_overview(self):
        """Open or close the overview. Returns whether it is open afterwards (jff can decline)."""
        return self.request("toggle-overview").get("open", False)

    def spawn_sh(self, line):
        self.request(f"spawn-sh {line}")

    # pointer

    def outputs(self):
        """Monitors, read from the snapshot a `watch outputs` connection starts with."""
        try:
            with connect_unix(self._path or socket_path(), timeout=5) as conn:
                conn.sendall(b"watch outputs\n")
                snapshot = json.loads(_read_line(conn))
        except (OSError, json.JSONDecodeError) as err:
            raise JffError(f"cannot read the monitors: {err}") from err
        return snapshot.get("outputs", [])

    def move_cursor(self, x, y):
        """Move the pointer to (x, y) in the shared space.

        On the pointer stream jff does not answer, so what comes back is (x, y) as asked, not
        where the pointer ended up (jff stops it at the edge of the screens): `cursor_position`
        says where it really is. Without a stream, where it ended up.
        """
        x, y = int(round(x)), int(round(y))
        if self._stream_call(lambda s: s.send(f"move-cursor {x} {y}")) is not None:
            return (x, y)
        reply = self.request(f"move-cursor {x} {y}")
        with self._lock:
            self._cursor = (reply["x"], reply["y"])
        return self._cursor

    def move_cursor_rel(self, dx, dy):
        """Move the pointer by (dx, dy) pixels from where it is now.

        Nothing comes back on the pointer stream. A jff without it moves from the position
        tracked here instead.
        """
        dx, dy = int(round(dx)), int(round(dy))
        if dx == 0 and dy == 0:
            return
        if self._stream_call(lambda s: s.send(f"move-cursor-rel {dx} {dy}")) is None:
            self.move_relative(dx, dy)

    def barrier(self):
        """Return once jff has handled every move sent so far (it only reads them in order)."""
        self._stream_call(lambda s: s.position(), kind="query")

    def ping(self):
        """Return once jff has answered `ping` (on the pointer stream: after every move sent before it)."""
        if self._stream_call(lambda s: s.ping(), kind="query") is None:
            self.request("ping")

    def cursor_known(self):
        """The position tracked without a pointer stream, or None. Never talks to jff."""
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

    def output_scale(self, name):
        """`output-scale NAME`: the scale a lit monitor is drawn at (1.5 is 150 %).

        Needs a jff with the `output-scale` command; an older one answers with an error
        (JffError).
        """
        return float(self.request(f"output-scale {self._monitor(name)}")["scale"])

    def set_output_scale(self, name, scale):
        """`output-scale NAME SCALE`: draw a lit monitor at `scale` (0.25 to 10).

        jff does not light the monitor again, so nothing on it moves to another monitor. Lasts
        until jff reloads its config. Returns the scale the monitor has now.
        """
        scale = float(scale)
        if not 0.25 <= scale <= 10:
            raise JffError(f"bad scale {scale!r}")
        return float(
            self.request(f"output-scale {self._monitor(name)} {scale:g}")["scale"]
        )

    def layer_all(self, op):
        """`layer-all hide|unhide|get`: put every panel aside (and give its room to the windows),
        bring them back, or only list the layers.

        Needs a jff with the `layer-all` command; an older one answers with an error (JffError),
        and so does `hide` while the session is locked. `hide` and `unhide` reply
        {"ok": true, "changed": 3, "layers": [...]}, `changed` being how many moved now.
        """
        if op not in ("hide", "unhide", "get"):
            raise JffError(f"unknown layer operation {op!r}")
        return self.request(f"layer-all {op}")

    @staticmethod
    def _monitor(name):
        if not name or any(c.isspace() for c in name):
            raise JffError(f"bad monitor name {name!r}")
        return name

    def scroll(self, direction, n=1):
        """Turn the mouse wheel `n` notches `up`, `down`, `left` or `right` where the pointer is."""
        if direction not in ("up", "down", "left", "right"):
            raise JffError(f"unknown scroll direction {direction!r}")
        return self.request(f"scroll {direction} {max(1, min(int(n), 100))}")

    def zoom(self, percent):
        """`zoom PERCENT`: the screen magnifier, `10` makes the zoom 10 % bigger, `-10` undoes that exactly.

        PERCENT is a whole number from 1 to 10000, negative to zoom out. Stops at the config's
        `zoom { max }` and at no zoom. Needs a jff with the `zoom` command; an older one answers
        with an error (JffError). Returns {"ok": true, "zoom": 120, "max": 2000}: the zoom it is
        going to, in percent (100 is no zoom).
        """
        percent = int(percent)
        if percent == 0 or abs(percent) > 10000:
            raise JffError(f"bad zoom percentage {percent!r}")
        return self.request(f"zoom {percent}")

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
        """Where the pointer is, jff's own answer when it has a pointer stream.

        Without one the position is tracked here, and the first time that means the middle of
        the first monitor.
        """
        asked = self._stream_call(lambda s: s.position(), kind="query")
        if asked is not None:
            return asked[0]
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
                conn = connect_unix(self._path or socket_path())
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
