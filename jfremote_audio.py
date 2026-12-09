"""The sound of one window, for the app's Gaming Mode.

PipeWire (through its PulseAudio layer) keeps a "sink input" for every program that plays sound.
`parec --monitor-stream=<index>` records one of them, as it plays, without touching the PC's own
sound or anything else that plays. This module finds the sink inputs that belong to a window and
turns them into one stream of 16 bit little endian stereo PCM at 48 kHz.

Which sink inputs belong to a window:
  1. the window's process (`pid` in jff's window list), or any program started by it. A browser
     plays its sound from a helper process of its own (`application.process.id` is not the
     window's pid, but the window's pid is one of its parents), and a game launched by Steam is a
     child of the game window's process.
  2. when no sink input matches by process (a window whose pid is not the one that plays, such as
     some X11 windows), the ones whose binary, name or icon is the window's `app_id`.
Two windows of one program share a process, so they share the sound as well.

Sink inputs come and go (a browser only has one while a tab plays), so they are looked at twice a
second: a tab that starts playing a minute later is heard from then on. Everything that plays at
once in the window is mixed.

Try it without the app:  python jfremote_audio.py <pid> [app_id]
"""

import array
import asyncio
import json
import shutil
import sys
import time

RATE = 48000
CHANNELS = 2
FRAME = 2 * CHANNELS  # bytes in one frame: 16 bit per channel
TICK = 0.01  # how often what has been recorded is sent on
POLL = 0.5  # how often the sink inputs are looked at
# What one recording may hold: older sound is dropped, so a link that stalls catches up with the
# window instead of playing everything late
MAX_BUFFER = RATE * FRAME // 5  # 200 ms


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


def matching(sink_inputs, window_pid, app_id=""):
    """The indexes of the sink inputs that belong to the window."""
    playing = [s for s in sink_inputs if not s.get("corked")]
    by_process = [
        s["index"]
        for s in playing
        if window_pid and (pid := stream_pid(s)) and window_pid in lineage(pid)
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


# --- recording and mixing ----------------------------------------------------------------------


class Tap:
    """One `parec` recording one sink input."""

    def __init__(self, index):
        self.index = index
        self.buf = bytearray()
        self.proc = None
        self.task = None
        self.dead = False

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            "parec",
            f"--monitor-stream={self.index}",
            "--format=s16le",
            f"--rate={RATE}",
            f"--channels={CHANNELS}",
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
                if len(self.buf) > MAX_BUFFER:
                    del self.buf[: len(self.buf) - MAX_BUFFER]
        finally:
            self.dead = True

    def take(self):
        """Everything recorded so far, whole frames only."""
        n = len(self.buf) // FRAME * FRAME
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
    total = array.array("i", bytes(max(len(c) for c in chunks) * 2))
    for chunk in chunks:
        samples = array.array("h")
        samples.frombytes(chunk)
        for i, v in enumerate(samples):
            total[i] += v
    return array.array("h", (max(-32768, min(32767, v)) for v in total)).tobytes()


class WindowAudio:
    """The sound of a window: `start()`, then `take()` every few milliseconds, then `close()`."""

    def __init__(self, window_pid, app_id=""):
        self.window_pid = window_pid
        self.app_id = app_id
        self.taps = {}
        self._follower = None

    def start(self):
        self._follower = asyncio.ensure_future(self._follow())

    async def _follow(self):
        while True:
            wanted = set(
                matching(await list_sink_inputs(), self.window_pid, self.app_id)
            )
            for index in list(self.taps):
                if index not in wanted or self.taps[index].dead:
                    self.taps.pop(index).stop()
            for index in wanted - set(self.taps):
                tap = Tap(index)
                try:
                    await tap.start()
                except OSError:
                    continue
                self.taps[index] = tap
            await asyncio.sleep(POLL)

    def take(self):
        """The sound recorded since the last call (empty while nothing plays), mixed."""
        ready = [c for c in (t.take() for t in self.taps.values()) if c]
        return mix(ready) if ready else b""

    def close(self):
        if self._follower:
            self._follower.cancel()
        for tap in self.taps.values():
            tap.stop()
        self.taps.clear()


# --- a way to try it ---------------------------------------------------------------------------


async def _try(window_pid, app_id):
    print(f"window pid {window_pid}, app_id {app_id!r}")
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
    print("belong to the window:", matching(inputs, window_pid, app_id) or "none")

    if "--record" in sys.argv:
        audio = WindowAudio(window_pid, app_id)
        audio.start()
        total = 0
        started = time.monotonic()
        while time.monotonic() - started < 5:
            total += len(audio.take())
            await asyncio.sleep(TICK)
        audio.close()
        print(f"recorded {total / (RATE * FRAME):.1f} s of sound in 5 s")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit("usage: python jfremote_audio.py <window pid> [app_id] [--record]")
    check_tools()
    asyncio.run(_try(int(args[0]), args[1] if len(args) > 1 else ""))
