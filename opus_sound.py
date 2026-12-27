"""Opus for the sound of a window, with the libopus every desktop has, and surround outputs for games.

A game plays 5.1 or 7.1 only on an output that has as many speakers, so one that is played on a phone
gets an output of its own (a null sink, nothing of it is heard at the PC).
"""

import ctypes
import json
import shutil
import struct
import subprocess

RATE = 48000
FRAMES = 480  # 10 ms
MAX_PACKET = 8000

# kbit/s: more than enough for games, and little next to the video
KBPS = {2: 160, 6: 384, 8: 512}

# libopus wants the channels in the order of Vorbis, Android plays them in the order of its masks
VORBIS = {
    2: ("front-left", "front-right"),
    6: ("front-left", "front-center", "front-right", "rear-left", "rear-right", "lfe"),
    8: (
        "front-left", "front-center", "front-right", "side-left", "side-right", "rear-left",
        "rear-right", "lfe",
    ),
}  # fmt: skip
SPEAKERS = {
    2: ("front-left", "front-right"),
    6: ("front-left", "front-right", "front-center", "lfe", "rear-left", "rear-right"),
    8: (
        "front-left", "front-right", "front-center", "lfe", "rear-left", "rear-right", "side-left",
        "side-right",
    ),
}  # fmt: skip

_LOW_DELAY = 2051  # opus_defines.h
_SET_BITRATE, _GET_LOOKAHEAD = 4002, 4027

_lib = None


class OpusError(Exception):
    pass


def _load():
    global _lib
    if _lib is None:
        try:
            lib = ctypes.CDLL("libopus.so.0")
        except OSError as err:
            raise OpusError(f"no libopus: {err}") from err
        create = lib.opus_multistream_surround_encoder_create
        create.restype = ctypes.c_void_p
        lib.opus_multistream_encoder_destroy.argtypes = [ctypes.c_void_p]
        lib.opus_multistream_encode.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int32,
        ]  # fmt: skip
        _lib = lib
    return _lib


class OpusEncoder:
    """16 bit PCM at 48 kHz, with the channels as in `VORBIS`, to packets of 10 ms."""

    def __init__(self, channels):
        lib = _load()
        streams, coupled, error = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        mapping = (ctypes.c_ubyte * channels)()
        self._enc = lib.opus_multistream_surround_encoder_create(
            RATE, channels, 1 if channels > 2 else 0, ctypes.byref(streams), ctypes.byref(coupled),
            mapping, _LOW_DELAY, ctypes.byref(error),
        )  # fmt: skip
        if not self._enc:
            raise OpusError(f"libopus says {error.value}")
        self.channels = channels
        self._ctl(_SET_BITRATE, ctypes.c_int32(KBPS[channels] * 1000))
        early = ctypes.c_int32()
        self._ctl(_GET_LOOKAHEAD, ctypes.byref(early))
        self._size = FRAMES * channels * 2
        self._pcm = bytearray()
        self._out = ctypes.create_string_buffer(MAX_PACKET)
        # RFC 7845: what a decoder starts with. Its table is what gives the phone its own order
        self.head = b"OpusHead" + struct.pack("<BBHIh", 1, channels, early.value, RATE, 0)
        if channels > 2:
            order = [VORBIS[channels].index(speaker) for speaker in SPEAKERS[channels]]
            self.head += bytes([1, streams.value, coupled.value, *(mapping[at] for at in order)])
        else:
            self.head += b"\0"

    def _ctl(self, request, value):
        code = _lib.opus_multistream_encoder_ctl(ctypes.c_void_p(self._enc), ctypes.c_int(request), value)
        if code:
            raise OpusError(f"libopus says {code} to {request}")

    def encode(self, pcm):
        """The packets `pcm` fills, with what was left of the last time."""
        self._pcm += pcm
        packets = []
        while len(self._pcm) >= self._size:
            packets.append(self._packet(bytes(self._pcm[: self._size])))
            del self._pcm[: self._size]
        return packets

    def flush(self):
        """What is left, when nothing more comes for now, filled up with silence."""
        return self.encode(bytes(self._size - len(self._pcm))) if self._pcm else []

    def _packet(self, pcm):
        size = _lib.opus_multistream_encode(self._enc, pcm, FRAMES, self._out, MAX_PACKET)
        if size < 0:
            raise OpusError(f"libopus says {size}")
        return self._out.raw[:size]

    def close(self):
        if self._enc:
            _lib.opus_multistream_encoder_destroy(self._enc)
            self._enc = None


def _pactl(*words):
    done = subprocess.run(["pactl", *words], capture_output=True, text=True, timeout=5, check=True)
    return done.stdout


class Speakers:
    """The surround outputs of the games on phones. Blocks: run it in a thread."""

    NAME = "jfremote"

    def __init__(self, pactl=_pactl):
        self._pactl = pactl
        self._made = {}  # name -> the module that is the output

    def start(self):
        """Take away what an earlier run left."""
        if shutil.which("pactl") is None:
            return
        for line in self._ask("list", "short", "modules").splitlines():
            if "module-null-sink" in line and f"sink_name={self.NAME}" in line:
                self._ask("unload-module", line.split()[0])

    def make(self, channels):
        """`(name, index)` of a new output, None when there can't be one."""
        name = next(
            name
            for name in (self.NAME, *(f"{self.NAME}-{n}" for n in range(2, 99)))
            if name not in self._made
        )
        module = self._ask(
            "load-module",
            "module-null-sink",
            f"sink_name={name}",
            f"rate={RATE}",
            f"channels={channels}",
            f"channel_map={','.join(SPEAKERS[channels])}",
            "sink_properties=device.description=Phone",
        ).strip()
        if not module.isdigit():
            return None
        self._made[name] = module
        try:
            sinks = json.loads(self._ask("-f", "json", "list", "sinks"))
            return name, next(sink["index"] for sink in sinks if sink["name"] == name)
        except (ValueError, KeyError, StopIteration):
            self.remove(name)
            return None

    def remove(self, name):
        """What plays there goes on at the PC."""
        module = self._made.pop(name, None)
        if module:
            self._ask("unload-module", module)

    def _ask(self, *words):
        try:
            return self._pactl(*words)
        except (OSError, subprocess.SubprocessError) as err:
            print(f"surround sound: {err}")
            return ""
