"""Tests: the sound of a window as Opus, and the surround outputs of games (opus_sound)."""

import array
import ctypes
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import opus_sound as op  # noqa: E402

try:
    lib = op._load()
except op.OpusError:
    lib = None
needs_opus = pytest.mark.skipif(lib is None, reason="no libopus")

# too low for the lfe channel to lose any of it
TONES = {
    speaker: 40 + 10 * n
    for n, speaker in enumerate(op.SPEAKERS[8])
}  # fmt: skip


def tones(channels, frames):
    """Every speaker plays its own."""
    pcm = array.array("h")
    for at in range(frames):
        for speaker in op.VORBIS[channels]:
            pcm.append(int(8000 * math.sin(2 * math.pi * TONES[speaker] * at / op.RATE)))
    return pcm.tobytes()


def decoded(head, packets):
    """What a phone's decoder makes of it: it goes by the table in the head."""
    channels = head[9]
    streams, coupled, table = (head[19], head[20], head[21:]) if head[18] else (1, 1, bytes([0, 1]))
    assert streams + coupled == channels == len(table)  # Android refuses anything else
    error = ctypes.c_int()
    lib.opus_multistream_decoder_create.restype = ctypes.c_void_p
    decoder = ctypes.c_void_p(
        lib.opus_multistream_decoder_create(
            op.RATE, channels, streams, coupled, table, ctypes.byref(error)
        )
    )
    assert error.value == 0
    out = array.array("h")
    for packet in packets:
        room = (ctypes.c_int16 * (op.FRAMES * channels))()
        got = lib.opus_multistream_decode(decoder, packet, len(packet), room, op.FRAMES, 0)
        assert got == op.FRAMES
        out.extend(room)
    lib.opus_multistream_decoder_destroy(decoder)
    return out


def loudest(samples):
    def strength(hz):
        parts = [2 * math.pi * hz * n / op.RATE for n in range(len(samples))]
        return math.hypot(
            sum(v * math.cos(p) for v, p in zip(samples, parts, strict=True)),
            sum(v * math.sin(p) for v, p in zip(samples, parts, strict=True)),
        )

    return max(TONES, key=lambda speaker: strength(TONES[speaker]))


@needs_opus
@pytest.mark.parametrize("channels", [2, 6, 8])
def test_every_speaker_gets_its_own_sound(channels):
    encoder = op.OpusEncoder(channels)
    pcm = tones(channels, op.FRAMES * 30)
    packets = []
    for at in range(0, len(pcm), 3000 * channels):  # what is recorded does not come in tens of ms
        packets += encoder.encode(pcm[at : at + 3000 * channels])
    assert len(packets) == 30
    sound = decoded(encoder.head, packets)
    encoder.close()
    late = sound[len(sound) // 3 :]  # after it settled, 0.2 s: 5 Hz apart
    late = late[: len(late) // channels * channels]
    assert [loudest(late[n::channels]) for n in range(channels)] == list(op.SPEAKERS[channels])
    assert sum(map(len, packets)) * 8 / 300 < op.KBPS[channels] * 1.3


@needs_opus
def test_the_end_of_a_sound_is_not_kept_back():
    encoder = op.OpusEncoder(2)
    assert encoder.encode(bytes(100)) == [] and len(encoder.flush()) == 1
    assert encoder.flush() == []
    encoder.close()


class FakePactl:
    def __init__(self):
        self.log, self.modules = [], {7: "module-null-sink sink_name=other"}

    def __call__(self, *words):
        self.log.append(" ".join(words))
        if words[0] == "load-module":
            number = max(self.modules) + 1
            self.modules[number] = " ".join(words[1:])
            return f"{number}\n"
        if words[0] == "unload-module":
            del self.modules[int(words[1])]
            return ""
        if words[-1] == "modules":
            return "".join(f"{n}\t{args}\t\n" for n, args in self.modules.items())
        names = [args.split("sink_name=")[1].split()[0] for args in self.modules.values()]
        return str([{"index": 40 + n, "name": name} for n, name in enumerate(names)]).replace("'", '"')


def test_surround_outputs_come_and_go(monkeypatch):
    monkeypatch.setattr(op.shutil, "which", lambda _: "/usr/bin/pactl")
    pactl = FakePactl()
    speakers = op.Speakers(pactl)
    assert speakers.make(6) == ("jfremote", 41) and speakers.make(8) == ("jfremote-2", 42)
    assert "channels=6 channel_map=front-left,front-right,front-center,lfe,rear-left,rear-right" in pactl.log[0]
    speakers.remove("jfremote")
    assert len(pactl.modules) == 2 and speakers.make(6)[0] == "jfremote"
    # killed, and started again: only its own go
    op.Speakers(pactl).start()
    assert list(pactl.modules) == [7]


def test_no_surround_without_pactl():
    def gone(*_):
        raise FileNotFoundError("pactl")

    assert op.Speakers(gone).make(6) is None
