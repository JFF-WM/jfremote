"""The sound of one window, for the app's Gaming Mode.

PipeWire (through its PulseAudio layer) keeps a "sink input" for every program that plays sound.
`parec --monitor-stream=<index>` records one of them, as it plays, without touching the PC's own
sound or anything else that plays. This module finds the sink inputs that belong to a window and
turns them into one stream of 16 bit little endian PCM at 48 kHz, stereo unless surround is asked for.

Which sink inputs belong to a window:
  1. the window's process (`pid` in jff's window list), or any program started by it. A browser
     plays its sound from a helper process of its own (`application.process.id` is not the
     window's pid, but the window's pid is one of its parents), and a game launched by Steam is a
     child of the game window's process.
  2. an X11 window (from xwayland-satellite or Xwayland) has the pid of that bridge, the one
     Wayland client of all X11 windows, which is never the pid that plays. The X server knows the
     real owner of each window, so the window is looked up there (by its class and title) and the
     pid of the app behind it is used as in 1. A window of a nested Xwayland of its own
     (`jff msg nested-x`) is that whole X server, so every app connected to it is the window's.
     See "X11 windows" below.
  3. when no sink input matches by process, the ones whose binary, name or icon is the window's
     `app_id`.
Two windows of one program share a process, so they share the sound as well.

Sink inputs come and go (a browser only has one while a tab plays), so they are looked at twice a
second: a tab that starts playing a minute later is heard from then on. Everything that plays at
once in the window is mixed.

Try it without the app:  python jfremote_audio.py <pid> [app_id] [title]
"""

import array
import asyncio
import itertools
import json
import os
import shutil
import socket
import struct
import sys
import time
import unicodedata

RATE = 48000
CHANNELS = 2
STEREO = ("front-left", "front-right")
TICK = 0.01  # how often what has been recorded is sent on
POLL = 0.5  # how often the sink inputs are looked at
# A recording that has delivered nothing for this long is not waited for: the others play on.
# Longer than the gap between two bursts of parec (one PipeWire quantum, 20 to 45 ms)
STALE = 0.06
# What one recording may hold: older sound is dropped, so a link that stalls catches up with the
# window instead of playing everything late
MAX_BUFFER = RATE // 5  # frames, 200 ms


class AudioError(Exception):
    pass


def check_tools():
    """Raises AudioError when `pactl` or `parec` is missing."""
    for tool in ("pactl", "parec"):
        if shutil.which(tool) is None:
            raise AudioError(f"{tool} is not installed on the PC")


# --- which sink inputs belong to a window ----------------------------------------------------


def parent_of(pid):
    """The parent process of `pid`, 0 when it is gone."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            data = f.read()
        # "pid (name) S ppid ...": the name may hold spaces and brackets, so split after the last ")"
        return int(data.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def lineage(pid):
    """`pid`, its parent, its parent's parent... up to (not including) init."""
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        yield pid
        pid = parent_of(pid)


def stream_pid(sink_input):
    try:
        return int(sink_input["properties"]["application.process.id"])
    except (KeyError, TypeError, ValueError):
        return None


def stream_names(sink_input):
    props = sink_input.get("properties") or {}
    keys = (
        "application.process.binary",
        "application.name",
        "application.icon_name",
        "application.id",
    )
    return {str(props[k]).lower() for k in keys if props.get(k)}


def matching(sink_inputs, window_pids, app_id=""):
    """The indexes of the sink inputs that belong to the window.

    `window_pids` is the pid of the window's process, or several (an X11 window's app may be
    found under more than one).
    """
    wanted = {window_pids} if isinstance(window_pids, int) else set(window_pids)
    wanted.discard(0)
    playing = [s for s in sink_inputs if not s.get("corked")]
    by_process = [
        s["index"]
        for s in playing
        if wanted and (pid := stream_pid(s)) and wanted & set(lineage(pid))
    ]
    if by_process or not app_id:
        return by_process
    app_id = app_id.lower()
    return [s["index"] for s in playing if app_id in stream_names(s)]


async def list_sink_inputs():
    try:
        proc = await asyncio.create_subprocess_exec(
            "pactl",
            "-f",
            "json",
            "list",
            "sink-inputs",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        data = json.loads(out)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


# --- X11 windows ---------------------------------------------------------------------------------
#
# jff has one Wayland client for every X11 window: xwayland-satellite (or, for `jff msg nested-x`, an
# Xwayland of its own), so the `pid` of an X11 window in its window list is that bridge's, and the
# program that plays the sound is somewhere else. Only the X server knows which process owns a
# window, so it is asked, the way jff itself does it (feature/x11_pid.rs): the X-Resource extension
# gives the pid the server read from the socket credentials of the app's connection (an app cannot
# fake it, unlike `_NET_WM_PID`, which is used only when the server has no X-Resource).
#
# This is a very small X11 client over the socket in /tmp/.X11-unix, with a short timeout on every
# read and write, and no authorization (the satellite starts Xwayland for the user alone, a server
# that wants a cookie refuses, and the window is then found by `app_id` like any other).

X11_DIR = "/tmp/.X11-unix"
X11_TIMEOUT = 0.25  # seconds a read or write of the X server may take
X11_POLL = 2.0  # how often an X11 window is looked up again
LOCAL_CLIENT_PID = (
    2  # X-Resource ResClientIdSpec mask: the pid from the socket credentials
)
ATOM_WM_NAME = 39  # predefined atoms of the core protocol
ATOM_WM_CLASS = 67


class X11Error(Exception):
    """The X server could not be asked (no socket, refused, too slow, nonsense)."""


class X11BadRequest(X11Error):
    """The X server answered a request with an error (a window that closed meanwhile, say)."""


def process_name(pid):
    """The name of a process (`comm`, 15 characters at most), lower case; "" when it is gone."""
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip().lower()
    except OSError:
        return ""


def is_x11_bridge(pid):
    """True when `pid` is xwayland-satellite or an Xwayland: the Wayland client of X11 windows.

    `comm` is cut at 15 characters (\"xwayland-satell\"), hence the prefix.
    """
    return process_name(pid).startswith("xwayland")


def _pad4(n):
    return (n + 3) & ~3


def _u32(data, at):
    chunk = data[at : at + 4]
    return struct.unpack("<I", chunk)[0] if len(chunk) == 4 else None


class X11Conn:
    """The few X11 requests needed to tell which process owns a window."""

    def __init__(self, display, directory=X11_DIR):
        number = display[1:].split(".")[0] if display.startswith(":") else ""
        if not number.isdigit():
            raise X11Error(f"DISPLAY={display!r} is not a local X display")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(X11_TIMEOUT)
        try:
            self.sock.connect(f"{directory}/X{number}")
            # little endian, protocol 11.0, no authorization name or data
            self.sock.sendall(bytes([ord("l"), 0, 11, 0] + [0] * 8))
            head = self._read(8)
            data = self._read(int.from_bytes(head[6:8], "little") * 4)
            if head[0] != 1:
                raise X11Error(
                    "the X server did not accept the connection (authorization?)"
                )
            # after the fixed part: the vendor string, the pixmap formats, then the first screen,
            # which starts with its root window
            vendor_len = int.from_bytes(data[16:18], "little")
            formats = data[21]
            root = _u32(data, 32 + _pad4(vendor_len) + 8 * formats)
            if root is None:
                raise X11Error("short X11 setup reply")
            self.root = root
        except OSError as err:
            self.close()
            raise X11Error(f"X11 {display}: {err}") from err
        except X11Error:
            self.close()
            raise

    def close(self):
        self.sock.close()

    def _read(self, n):
        out = bytearray()
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise X11Error("the X server closed the connection")
            out += chunk
        return bytes(out)

    def call(self, request):
        """Sends a request, returns its reply as (32 byte header, rest). Events are skipped."""
        try:
            self.sock.sendall(request)
            while True:
                head = self._read(32)
                if head[0] == 1:
                    extra = _u32(head, 4) * 4
                    if extra > 1 << 20:
                        raise X11Error("X11 reply is too long")
                    return head, self._read(extra)
                if head[0] == 0:
                    raise X11BadRequest(f"X11 error {head[1]} on request {head[10]}")
        except OSError as err:
            raise X11Error(f"X11 request: {err}") from err

    def query_tree(self, window):
        """`QueryTree`: the children of `window`."""
        head, data = self.call(bytes([15, 0, 2, 0]) + struct.pack("<I", window))
        count = int.from_bytes(head[16:18], "little")
        return list(struct.unpack(f"<{count}I", data[: 4 * count]))

    def query_extension(self, name):
        """The major opcode of an extension, None when the server has none."""
        raw = name.encode()
        words = 2 + _pad4(len(raw)) // 4
        request = bytes([98, 0]) + struct.pack("<HH", words, len(raw)) + b"\0\0" + raw
        head, _ = self.call(request.ljust(8 + _pad4(len(raw)), b"\0"))
        return head[9] if head[8] else None

    def atom(self, name):
        """`InternAtom` without creating it: 0 when the server does not know the name."""
        raw = name.encode()
        words = 2 + _pad4(len(raw)) // 4
        request = bytes([16, 1]) + struct.pack("<HH", words, len(raw)) + b"\0\0" + raw
        head, _ = self.call(request.ljust(8 + _pad4(len(raw)), b"\0"))
        return _u32(head, 8) or 0

    def property(self, window, prop):
        """`GetProperty` of any type, the first 1024 bytes. Empty when it is not set."""
        request = bytes([20, 0, 6, 0]) + struct.pack("<5I", window, prop, 0, 0, 256)
        head, data = self.call(request)
        size = (_u32(head, 16) or 0) * head[1] // 8
        return data[:size]

    def wm_class(self, window):
        """(instance, class) of a window, None when it has no WM_CLASS."""
        raw = self.property(window, ATOM_WM_CLASS)
        if not raw:
            return None
        parts = raw.decode("utf-8", "replace").split("\0")
        return parts[0], parts[1] if len(parts) > 1 else parts[0]

    def title(self, window):
        """The title jff shows for the window: `_NET_WM_NAME`, else `WM_NAME`, cleaned up."""
        net = self.atom("_NET_WM_NAME")
        raw = self.property(window, net) if net else b""
        if not raw:
            raw = self.property(window, ATOM_WM_NAME)
        text = raw.decode("utf-8", "replace")
        # control characters become spaces, like jff's own title
        return "".join(
            " " if unicodedata.category(c) == "Cc" else c for c in text
        ).strip()

    def client_pid(self, xres, window):
        """X-Resource `ResQueryClientIds`: the pid of the client that owns `window`."""
        request = bytes([xres, 4, 4, 0]) + struct.pack(
            "<3I", 1, window, LOCAL_CLIENT_PID
        )
        head, data = self.call(request)
        at = 0
        for _ in range(_u32(head, 8) or 0):
            mask, length = _u32(data, at + 4), _u32(data, at + 8)
            if mask is None or length is None:
                break
            value = data[at + 12 : at + 12 + length]
            if mask == LOCAL_CLIENT_PID and len(value) >= 4:
                return _u32(value, 0) or None
            at += 12 + length
        return None

    def net_wm_pid(self, window):
        """`_NET_WM_PID`, which the app writes itself: only for a server without X-Resource."""
        atom = self.atom("_NET_WM_PID")
        raw = self.property(window, atom) if atom else b""
        return _u32(raw, 0) or None

    def app_windows(self):
        """Windows with a WM_CLASS: the root's children, or theirs when a frame holds them."""
        found = []
        for child in self.query_tree(self.root):
            try:
                if self.wm_class(child):
                    found.append(child)
                else:
                    found += [w for w in self.query_tree(child) if self.wm_class(w)]
            except X11BadRequest:
                continue  # closed while looking
        return found

    def client_pids(self, xres):
        """X-Resource `ResQueryClients`, then the pid of each: every app connected to the server."""
        head, data = self.call(bytes([xres, 1, 1, 0]))
        pids = []
        for i in range(_u32(head, 8) or 0):
            base = _u32(data, 8 * i)  # (resource base, resource mask) for each client
            if not base:
                continue  # the server's own pseudo client
            try:
                pid = self.client_pid(xres, base)
            except X11BadRequest:
                continue  # left while looking
            if pid:
                pids.append(pid)
        return list(dict.fromkeys(pids))


def xwayland_display(pid):
    """The display (":2") of a rootful Xwayland, from its command line; None for anything else.

    `jff msg nested-x` starts one Xwayland per game with the display as its first argument. The
    satellite's own Xwayland is not asked: the satellite is a different process and its windows
    are told apart by class and title.
    """
    if process_name(pid) != "xwayland":
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            args = f.read().decode("utf-8", "replace").split("\0")
    except OSError:
        return None
    return next((a for a in args[1:] if a[:1] == ":" and a[1:].isdigit()), None)


def x11_client_pids(display, directory=X11_DIR):
    """The pids of all the apps connected to the X server `display`; empty when it cannot be asked."""
    try:
        conn = X11Conn(display, directory)
    except X11Error:
        return []
    try:
        xres = conn.query_extension("X-Resource")
        if xres is None:
            return []
        return [p for p in conn.client_pids(xres) if not is_x11_bridge(p)]
    except X11Error:
        return []
    finally:
        conn.close()


def x11_displays(directory=X11_DIR):
    """The X displays to ask: $DISPLAY first, then every socket there is (":0", ":1"...)."""
    names = []
    if os.environ.get("DISPLAY"):
        names.append(os.environ["DISPLAY"])
    try:
        for entry in sorted(os.listdir(directory)):
            if (
                entry[:1] == "X"
                and entry[1:].isdigit()
                and f":{entry[1:]}" not in names
            ):
                names.append(f":{entry[1:]}")
    except OSError:
        pass
    return names


def x11_window_pids(app_id, title="", directory=X11_DIR, displays=None):
    """The pids of the apps that own the X11 window with this app id and title.

    The best match wins: class and title both, else the class alone, else the title alone. Empty
    when no X server can be asked or nothing matches. Blocking (a few X requests per display): run
    it in a thread.
    """
    app = (app_id or "").lower()
    tiers = ([], [], [])
    for display in displays if displays is not None else x11_displays(directory):
        try:
            conn = X11Conn(display, directory)
        except X11Error:
            continue
        try:
            xres = conn.query_extension("X-Resource")
            for window in conn.app_windows():
                try:
                    instance, klass = conn.wm_class(window)
                    name = conn.title(window)
                    pid = conn.client_pid(xres, window) if xres is not None else None
                    pid = pid or conn.net_wm_pid(window)
                except X11BadRequest:
                    continue
                if not pid or is_x11_bridge(pid):
                    continue
                same_class = bool(app) and app in (instance.lower(), klass.lower())
                same_title = bool(title) and name == title
                if same_class and same_title:
                    tiers[0].append(pid)
                elif same_class:
                    tiers[1].append(pid)
                elif same_title:
                    tiers[2].append(pid)
        except X11Error:
            pass
        finally:
            conn.close()
    for tier in tiers:
        if tier:
            return list(dict.fromkeys(tier))
    return []


def x11_pids_of_window(window_pid, app_id="", title=""):
    """The apps whose sound is that of an X11 window of jff (blocking: run it in a thread).

    A nested Xwayland is a window that is the whole X server: all its clients. Any other X11
    window is found in the satellite's X server by its class and title.
    """
    display = xwayland_display(window_pid) if window_pid else None
    if display:
        return x11_client_pids(display)
    return x11_window_pids(app_id, title)


# --- recording and mixing ----------------------------------------------------------------------


class Tap:
    """One `parec` recording one sink input."""

    def __init__(self, index, channel_map):
        self.index = index
        self.channel_map = channel_map
        self.frame = 2 * len(channel_map)  # bytes of a frame: 16 bit per channel
        self.buf = bytearray()
        self.proc = None
        self.task = None
        self.dead = False
        self.last_data = time.monotonic()  # when parec last delivered something

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            "parec",
            f"--monitor-stream={self.index}",
            "--format=s16le",
            f"--rate={RATE}",
            f"--channels={len(self.channel_map)}",
            f"--channel-map={','.join(self.channel_map)}",
            "--latency-msec=20",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.task = asyncio.ensure_future(self._pump())

    async def _pump(self):
        try:
            while True:
                data = await self.proc.stdout.read(4096)
                if not data:
                    break  # the program stopped playing, or parec went away
                self.buf += data
                self.last_data = time.monotonic()
                if self.frames() > MAX_BUFFER:
                    # whole frames only, or left and right would swap
                    del self.buf[: (self.frames() - MAX_BUFFER) * self.frame]
        finally:
            self.dead = True

    def frames(self):
        """How many whole frames are waiting."""
        return len(self.buf) // self.frame

    def take(self, frames):
        """The first `frames` frames that were recorded (at most what is there)."""
        n = min(frames, self.frames()) * self.frame
        if not n:
            return b""
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def stop(self):
        if self.task:
            self.task.cancel()
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            asyncio.ensure_future(proc.wait())  # no zombie


def mix(chunks):
    """Adds 16 bit buffers together (a shorter one is padded with silence), clipping the sum."""
    if len(chunks) == 1:
        return chunks[0]
    arrays = []
    for chunk in chunks:
        samples = array.array("h")
        samples.frombytes(chunk)
        arrays.append(samples)
    return array.array(
        "h",
        (
            32767 if v > 32767 else -32768 if v < -32768 else v
            for v in map(sum, itertools.zip_longest(*arrays, fillvalue=0))
        ),
    ).tobytes()


class WindowAudio:
    """The sound of a window: `start()`, then `take()` every few milliseconds, then `close()`."""

    def __init__(self, window_pid, app_id="", title="", channel_map=STEREO, sink=None):
        self.channel_map = channel_map
        self.sink = sink  # the index of the output it is brought to
        self._brought = set()
        self.window_pid = window_pid
        self.app_id = app_id
        self.title = title
        self.taps = {}
        self._follower = None
        self._bridged = (
            False  # an X11 window: window_pid is the bridge's, not the app's
        )
        self._x11_pids = []
        self._x11_next = 0.0

    def start(self):
        self._bridged = not self.window_pid or is_x11_bridge(self.window_pid)
        self._follower = asyncio.ensure_future(self._follow())

    async def _pids(self):
        """The processes whose sound is the window's."""
        if not self._bridged:
            return [self.window_pid]
        now = time.monotonic()
        if now >= self._x11_next:
            self._x11_next = now + X11_POLL
            self._x11_pids = await asyncio.get_running_loop().run_in_executor(
                None, x11_pids_of_window, self.window_pid, self.app_id, self.title
            )
        return self._x11_pids

    async def _follow(self):
        while True:
            inputs = await list_sink_inputs()
            wanted = set(matching(inputs, await self._pids(), self.app_id))
            if self.sink is not None:
                await self._bring(s for s in inputs if s["index"] in wanted)
            for index in list(self.taps):
                if index not in wanted or self.taps[index].dead:
                    self.taps.pop(index).stop()
            for index in wanted - set(self.taps):
                tap = Tap(index, self.channel_map)
                try:
                    await tap.start()
                except OSError:
                    continue
                self.taps[index] = tap
            await asyncio.sleep(POLL)

    async def _bring(self, inputs):
        """What the window plays elsewhere (a program that chose before the phone came) goes to `sink`."""
        for sink_input in inputs:
            index = sink_input["index"]
            if sink_input.get("sink") == self.sink or index in self._brought:
                continue
            self._brought.add(index)
            try:
                proc = await asyncio.create_subprocess_exec(
                    "pactl",
                    "move-sink-input",
                    str(index),
                    str(self.sink),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
            except OSError:
                pass

    def take(self):
        """The sound of the window since the last call (empty while nothing plays), mixed.

        The recordings are mixed in lockstep: each one is read by the same number of frames, the
        most that all of them have. Parec delivers in bursts that do not line up between two
        recordings, so reading each one "up to what the clock says" lets a recording that has no
        burst yet fall behind and then come in later, which shifts it against the others by a
        different amount each time: that is a click in the mix. Waiting for the slowest one keeps
        them aligned instead (a burst is at most one quantum away). A recording that has been
        silent for [STALE] is not waited for, and is mixed in again when it delivers.
        """
        now = time.monotonic()
        live = [
            t for t in self.taps.values() if t.frames() or now - t.last_data < STALE
        ]
        if not live:
            return b""
        n = min(t.frames() for t in live)
        if not n:
            return b""
        return mix([t.take(n) for t in live])

    def close(self):
        if self._follower:
            self._follower.cancel()
        for tap in self.taps.values():
            tap.stop()
        self.taps.clear()


# --- a way to try it ---------------------------------------------------------------------------


async def _try(window_pid, app_id, title=""):
    print(f"window pid {window_pid}, app_id {app_id!r}, title {title!r}")
    pids = [window_pid]
    if not window_pid or is_x11_bridge(window_pid):
        pids = x11_pids_of_window(window_pid, app_id, title)
        nested = xwayland_display(window_pid) if window_pid else None
        what = (
            f"the nested Xwayland on {nested}: all its clients are"
            if nested
            else "its app is"
        )
        print(
            f"an X11 window (pid {window_pid} is {process_name(window_pid) or 'unknown'}): "
            f"the X server says {what} pid {pids or 'unknown'}"
        )
    inputs = await list_sink_inputs()
    if not inputs:
        print("no sink inputs: nothing is playing sound right now")
    for s in inputs:
        pid = stream_pid(s)
        chain = " <- ".join(map(str, lineage(pid))) if pid else "?"
        print(
            f"  sink input {s['index']}: {s['properties'].get('application.name')} "
            f"pid {pid} ({chain}){' corked' if s.get('corked') else ''}"
        )
    print("belong to the window:", matching(inputs, pids, app_id) or "none")

    if "--record" in sys.argv:
        audio = WindowAudio(window_pid, app_id, title)
        audio.start()
        total = 0
        started = time.monotonic()
        while time.monotonic() - started < 5:
            total += len(audio.take())
            await asyncio.sleep(TICK)
        audio.close()
        print(f"recorded {total / (RATE * 2 * CHANNELS):.1f} s of sound in 5 s")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(
            "usage: python jfremote_audio.py <window pid> [app_id] [title] [--record]"
        )
    check_tools()
    asyncio.run(
        _try(
            int(args[0]),
            args[1] if len(args) > 1 else "",
            args[2] if len(args) > 2 else "",
        )
    )
