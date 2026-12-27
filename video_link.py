"""Gaming Mode's video over UDP, where a lost packet does not hold up the ones behind it.

Every frame is cut into packets, with some spare ones that can stand in for any that get lost
(Reed-Solomon). What they cannot repair the phone asks for again, and when that takes too long it asks
for a keyframe and goes on from there. The websocket stays: it hands out the key, and carries the video
until UDP works, and again when it stops working.

A packet is `[u32 id][u32 number]` and, encrypted with AES-GCM, its content:

    phone <- PC   0, epoch u8, frame u32, index u16, data u16, parity u8, size u32, and the shard
                  3, the same of a keyframe
                  1, the clock of the report it answers, u32
    phone -> PC   2, flags u8 (1 = needs a keyframe), its clock in ms u32, highest number u32,
                  packets u32 and bytes u64 that arrived, then what is missing: frame u32, count u8
                  and count times index u16, count 255 for all of a frame

The first `data` shards are the frame, the ones after it the spare ones. Both go round the blocks: the
first is of block 0, the second of block 1. A block has at most BLOCK data shards and `parity` spare ones.
"""

import asyncio
import base64
import collections
import itertools
import math
import secrets
import struct
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SHARD = 1150  # with all headers below the 1280 that every tunnel takes
BLOCK = 48
SPARE_MAX = 24
SPARE_FOR_LOSS = 1.5  # so much more than what gets lost: losses come in bunches
SPARE_LOSS_MAX = 0.2  # a link that loses more than this has too much to do: no more on top
BURST = 24  # packets in a go, then a breath, or the access point drops the end of a keyframe
KEEP_S = 0.5  # how long a frame can be asked for again
AGAIN_PART = 0.5  # of the packets, for the ones that are sent again: more would choke a slow link
AGAIN_FRAMES = 15  # worth of them at once, after a moment without any
WORKS_S = 0.3  # the phone answers this quickly: UDP works
GONE_S = 3.0  # no answer for this long: back to the websocket
KEY_GAP_S = 0.7

_CLEAR = struct.Struct(">II")
_VIDEO = struct.Struct(">BBIHHBI")
_REPORT = struct.Struct(">BBIIIQ")
_TO_PHONE, _TO_PC = b"\0\0\0\0\0\0\0\0", b"\1\0\0\0\0\0\0\0"

# GF(256) with x^8 + x^4 + x^3 + x^2 + 1
_EXP = [1]
for _ in range(509):
    _EXP.append(_EXP[-1] << 1 ^ (0x11D if _EXP[-1] & 0x80 else 0))
_LOG = {value: power for power, value in enumerate(_EXP[:255])}


def _times(a, b):
    return _EXP[_LOG[a] + _LOG[b]] if a and b else 0


_TIMES = [bytes(_times(factor, value) for value in range(256)) for factor in range(256)]


def factor(spare, data):
    """What data shard `data` of a block counts for in its spare shard `spare`: a Cauchy matrix, any
    square part of which can be solved."""
    return _EXP[255 - _LOG[255 - spare ^ data]]


def spare_shards(shards, count):
    size = len(shards[0])
    out = []
    for spare in range(count):
        total = 0
        for data, shard in enumerate(shards):
            total ^= int.from_bytes(shard.translate(_TIMES[factor(spare, data)]), "little")
        out.append(total.to_bytes(size, "little"))
    return out


def cut(frame, epoch, number, loss=0.0):
    """The contents of the packets of a frame."""
    data = math.ceil(len(frame) / SHARD)
    size = math.ceil(len(frame) / data)
    frame_size = len(frame)
    kind = 3 if frame[7] & 1 else 0
    frame = frame.ljust(data * size, b"\0")
    shards = [frame[at : at + size] for at in range(0, len(frame), size)]
    blocks = math.ceil(data / BLOCK)
    most = math.ceil(data / blocks)
    spare = min(SPARE_MAX, 1 + math.ceil(most * min(loss, SPARE_LOSS_MAX) * SPARE_FOR_LOSS))
    made = [spare_shards(shards[block::blocks], spare) for block in range(blocks)]
    shards += [made[block][at] for at in range(spare) for block in range(blocks)]
    return [
        _VIDEO.pack(kind, epoch, number, index, data, spare, frame_size) + shard
        for index, shard in enumerate(shards)
    ]


class Endpoint(asyncio.DatagramProtocol):
    """The one UDP socket of all phones, on the same port as the websockets."""

    def __init__(self):
        self.links = {}
        self._transport = None

    async def open(self, host, port):
        """False when the port is taken."""
        if self._transport is None or self._transport.is_closing():
            loop = asyncio.get_running_loop()
            try:
                await loop.create_datagram_endpoint(lambda: self, local_addr=(host, port))
            except OSError as err:
                print(f"video: no UDP, the video goes over the websocket: {err}")
                return False
        return True

    def connection_made(self, transport):
        self._transport = transport
        try:
            transport.get_extra_info("socket").setsockopt(1, 7, 4 << 20)  # SOL_SOCKET, SO_SNDBUF
        except OSError:
            pass

    def datagram_received(self, data, addr):
        link = self.links.get(int.from_bytes(data[:4], "big"))
        if link is not None:
            link.received(data, addr)

    def error_received(self, exc):
        pass  # the phone is away for a moment

    def send(self, packet, addr):
        # what waits here is too old to be of use
        if self._transport.get_write_buffer_size() < 1 << 20:
            self._transport.sendto(packet, addr)

    def close(self):
        if self._transport is not None:
            self._transport.close()


class VideoLink:
    """The way of one stream's video to a phone. `tell` sends a dict over the websocket, `send_slow`
    a frame, `need_key` asks jff for a keyframe."""

    def __init__(self, endpoint, tell, send_slow, need_key, clock=time.monotonic):
        self._endpoint, self._tell, self._send_slow = endpoint, tell, send_slow
        self._need_key, self._clock = need_key, clock
        self.fast = False  # over UDP
        self.loss = 0.0  # for the spare packets: quickly up, slowly down
        self.lost_now = 0.0
        self._id = None
        self._addr = None
        self._epoch = 0
        self._frame = 0
        self._number = 0
        self._bytes = 0
        self._sent = collections.deque()  # (number, when, bytes so far) of packets not known to be past
        self._frames = collections.OrderedDict()  # number -> (when, contents)
        self._heard = 0, 0.0, 0  # the newest packet that arrived
        self._heard_at = float("-inf")  # when it was sent
        self._last_report = -1
        self._report = (0, 0, 0)  # highest number, packets, bytes
        self._waiting = 0
        self._rtt = 0.0
        self._loss_from = None
        self._key_at = float("-inf")
        self._usual = 0.0  # packets in a frame
        self._again_left = 50.0

    async def offer(self):
        """The phone can take video over UDP."""
        self._id = secrets.randbits(32)
        key = secrets.token_bytes(16)
        self._cipher = AESGCM(key)
        self._endpoint.links[self._id] = self
        await self._tell({"udp": {"id": self._id, "key": base64.b64encode(key).decode()}})

    def close(self):
        self._endpoint.links.pop(self._id, None)

    async def new_stream(self):
        """The frames from here on are another stream's, which the websocket just told about."""
        if self.fast:
            await self._begin()

    async def _begin(self):
        # frames of an epoch wait on the phone until the websocket has said this
        self._epoch = self._epoch % 255 + 1
        await self._tell({"udp": {"epoch": self._epoch, "from": self._frame}})

    async def send(self, frame):
        now = self._clock()
        if not self.fast and self._id is not None and now - self._heard_at < WORKS_S:
            await self._begin()
            self.fast = True
        elif self.fast and (now - self._heard_at > GONE_S or self._number > 0xFFFF0000):
            self.fast = False
            await self._tell({"udp": {"epoch": 0}})
            self._need_key()
        if not self.fast:
            await self._send_slow(frame)
            return
        contents = cut(frame, self._epoch, self._frame, self.loss)
        self._frames[self._frame] = now, contents
        self._frame += 1
        self._usual += (len(contents) - self._usual) / 30 if self._usual else len(contents)
        most = 50 + AGAIN_FRAMES * self._usual
        self._again_left = min(most, self._again_left + len(contents) * AGAIN_PART)
        while next(iter(self._frames.values()))[0] < now - KEEP_S:
            self._frames.popitem(last=False)
        for burst in itertools.count(0, BURST):
            for content in contents[burst : burst + BURST]:
                self._put(content)
            if burst + BURST >= len(contents):
                return
            await asyncio.sleep(0.001)

    def _put(self, content):
        number = self._number
        self._number += 1
        clear = _CLEAR.pack(self._id, number)
        self._bytes += len(content)
        self._sent.append((number, self._clock(), self._bytes))
        nonce = _TO_PHONE + number.to_bytes(4, "big")
        self._endpoint.send(clear + self._cipher.encrypt(nonce, content, clear), self._addr)

    def received(self, packet, addr):
        if len(packet) < 8 + 16 + _REPORT.size:
            return
        clear, number = packet[:8], int.from_bytes(packet[4:8], "big")
        if number <= self._last_report:
            return  # an older one, or somebody plays it again
        try:
            content = self._cipher.decrypt(_TO_PC + packet[4:8], packet[8:], clear)
        except InvalidTag:
            return
        kind, flags, phone_ms, highest, packets, size = _REPORT.unpack_from(content)
        if kind != 2:
            return
        self._last_report, self._addr = number, addr
        now = self._clock()
        if packets:
            while self._sent and self._sent[0][0] <= highest:
                self._heard = self._sent.popleft()
                self._heard_at = max(self._heard_at, self._heard[1])
                took = (now - self._heard[1]) * 1000
                self._rtt = min(took, self._rtt + 0.1) if self._rtt else took
            self._waiting = self._bytes - self._heard[2]
            self._report = highest, packets, size
            self._measure(now)
        while self._sent and self._sent[0][1] < now - 2 * GONE_S:
            self._sent.popleft()
        self._put(struct.pack(">BI", 1, phone_ms))
        if self.fast:
            if flags & 1 and now - self._key_at > KEY_GAP_S:
                self._key_at = now
                self._need_key()
            self._again(content[_REPORT.size :])

    def _measure(self, now):
        highest, packets, _ = self._report
        if self._loss_from is None:
            self._loss_from = now, highest, packets
        since, number, before = self._loss_from
        if now - since < 0.5 or highest - number < 20:
            return
        lost = 1 - (packets - before) / (highest - number)
        self.loss = max(0.0, min(1.0, max(lost, self.loss * 0.9)))
        self.lost_now = max(0.0, lost)
        self._loss_from = now, highest, packets

    def _again(self, wanted):
        at = 0
        while at + 5 <= len(wanted):
            frame, count = struct.unpack_from(">IB", wanted, at)
            at += 5
            contents = self._frames.get(frame, (0, ()))[1]
            if count == 255:
                indexes = range(len(contents))
            else:
                if at + 2 * count > len(wanted):
                    return
                indexes = struct.unpack_from(f">{count}H", wanted, at)
                at += 2 * count
            for index in indexes:
                if index >= len(contents) or self._again_left < 1:
                    break
                self._again_left -= 1
                self._put(contents[index])

    def video_part(self, kbps):
        """How much of what the link takes is for the video, the rest is for the spare packets."""
        return int(kbps / (1 + min(self.loss, SPARE_LOSS_MAX) * SPARE_FOR_LOSS))

    def forget_loss(self):
        """The bitrate changed: what got lost before says nothing about now."""
        self.lost_now = 0.0
        self._loss_from = None
        self._key_at = float("-inf")  # one that fits now, if the phone waits for one

    def read(self):
        """What `PhoneSocket.read` says of a TCP connection: bytes that arrived, on their way, round trip."""
        return self._report[2], int(self._waiting * (1 - self.lost_now)), self._rtt
