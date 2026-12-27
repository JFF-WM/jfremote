"""Tests: the video over UDP (video_link), with the phone's side made here."""

import asyncio
import base64
import itertools
import os
import struct
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import video_link as v  # noqa: E402


def frame(size, key=False):
    return struct.pack(">IIHHQ", size, int(key), 64, 64, 1) + os.urandom(size)


def solve(rows, sums):
    """The shards of which `sums` are what they add up to by `rows`, by elimination."""
    size, rows, sums = len(rows), [list(row) for row in rows], [bytes(s) for s in sums]
    add = lambda a, b: bytes(x ^ y for x, y in zip(a, b))  # noqa: E731
    for n in range(size):
        pivot = next(m for m in range(n, size) if rows[m][n])
        rows[n], rows[pivot], sums[n], sums[pivot] = rows[pivot], rows[n], sums[pivot], sums[n]
        scale = next(x for x in range(256) if v._times(rows[n][n], x) == 1)
        rows[n] = [v._times(x, scale) for x in rows[n]]
        sums[n] = sums[n].translate(v._TIMES[scale])
        for m in range(size):
            if m != n and (by := rows[m][n]):
                rows[m] = [x ^ v._times(y, by) for x, y in zip(rows[m], rows[n])]
                sums[m] = add(sums[m], sums[n].translate(v._TIMES[by]))
    return sums


def test_any_spare_shards_make_up_for_any_lost_ones():
    shards = [os.urandom(20) for _ in range(6)]
    spare = v.spare_shards(shards, 3)
    for lost in itertools.combinations(range(6), 3):
        sums = []
        for row, total in enumerate(spare):
            for n, shard in enumerate(shards):
                if n not in lost:
                    total = bytes(a ^ b for a, b in zip(total, shard.translate(v._TIMES[v.factor(row, n)])))
            sums.append(total)
        rows = [[v.factor(row, n) for n in lost] for row in range(3)]
        assert solve(rows, sums) == [shards[n] for n in lost]


@pytest.mark.parametrize("size", [1, 1150, 1151, 200_000])
def test_a_frame_in_packets(size):
    whole = frame(size, key=True)
    packets = v.cut(whole, 7, 42, loss=0.1)
    kind, epoch, number, _, data, spare, length = v._VIDEO.unpack_from(packets[0])
    assert (kind, epoch, number, length) == (3, 7, 42, len(whole))
    assert b"".join(p[v._VIDEO.size :] for p in packets[:data])[:length] == whole
    assert len(packets) == data + spare * -(-data // v.BLOCK)
    assert max(map(len, packets)) + 24 <= 1232  # what fits a tunnel
    assert len(v.cut(whole, 7, 42)) < len(packets) or data == 1


class Phone:
    def __init__(self):
        self.now, self.told, self.slow, self.keys, self.links = 100.0, [], [], 0, {}
        self.packets, self.reports = [], 0
        self.link = v.VideoLink(self, self.tell, self.send_slow, self.key, lambda: self.now)

    async def tell(self, message):
        self.told.append(message["udp"])

    async def send_slow(self, data):
        self.slow.append(data)

    def key(self):
        self.keys += 1

    def send(self, packet, addr):  # the endpoint's
        assert addr == "phone"
        self.packets.append(packet)

    def content(self, packet):
        cipher = AESGCM(base64.b64decode(self.told[0]["key"]))
        return cipher.decrypt(bytes(8) + packet[4:8], packet[8:], packet[:8])

    def report(self, flags=0, missing=b"", lost=0, number=None):
        number = self.reports if number is None else number
        self.reports = max(self.reports, number) + 1
        clear = struct.pack(">II", self.told[0]["id"], number)
        count = len(self.packets)
        content = v._REPORT.pack(2, flags, 5, max(0, count - 1), count - lost, 1000 * count) + missing
        cipher = AESGCM(base64.b64decode(self.told[0]["key"]))
        self.link.received(clear + cipher.encrypt(b"\1" + bytes(7) + clear[4:], content, clear), "phone")

    async def start(self):
        await self.link.offer()
        self.report()
        self.report()


def run(test):
    asyncio.run(test(Phone()))


def test_it_goes_over_udp_once_that_works_and_back():
    async def test(phone):
        await phone.link.send(b"early")
        await phone.link.offer()
        await phone.link.send(b"first")
        assert phone.slow == [b"early", b"first"]
        phone.report()
        phone.report()
        await phone.link.send(frame(3000))
        assert phone.told[-1] == {"epoch": 1, "from": 0} and phone.link.fast
        assert phone.content(phone.packets[-1])[0] == 0 and len(phone.slow) == 2
        await phone.link.new_stream()
        assert phone.told[-1] == {"epoch": 2, "from": 1}
        phone.now += v.GONE_S + 0.1
        await phone.link.send(b"late")
        assert phone.told[-1] == {"epoch": 0} and phone.slow[-1] == b"late" and phone.keys == 1

    run(test)


def test_what_is_missing_is_sent_again():
    async def test(phone):
        await phone.start()
        await phone.link.send(frame(3000))
        await phone.link.send(frame(3000))
        there = len(phone.packets)
        phone.report(missing=struct.pack(">IBH", 0, 1, 2) + struct.pack(">IB", 1, 255) + struct.pack(">IB", 9, 255))
        again = [phone.content(p) for p in phone.packets[there:]]
        assert again[0][0] == 1  # the answer to the report
        assert [v._VIDEO.unpack_from(c)[2:4] for c in again[1:]] == [(0, 2), (1, 0), (1, 1), (1, 2), (1, 3)]

    run(test)


def test_sending_again_does_not_choke_a_slow_link():
    async def test(phone):
        await phone.start()
        for _ in range(20):
            await phone.link.send(frame(20000))
        video = len(phone.packets)
        for _ in range(50):
            phone.report(missing=b"".join(struct.pack(">IB", n, 255) for n in range(20)))
        assert len(phone.packets) - video - 50 <= video * v.AGAIN_PART + 50

    run(test)


def test_a_keyframe_is_asked_for_once_in_a_while():
    async def test(phone):
        await phone.start()
        await phone.link.send(frame(100))
        for _ in range(5):
            phone.report(flags=1)
        assert phone.keys == 1
        phone.now += v.KEY_GAP_S + 0.1
        phone.report(flags=1)
        assert phone.keys == 2

    run(test)


def test_nobody_else_gets_in():
    async def test(phone):
        await phone.start()
        before = len(phone.packets)
        phone.report(number=0)  # played again
        phone.link.received(struct.pack(">II", phone.told[0]["id"], 99) + os.urandom(60), "thief")
        phone.link.received(b"short", "thief")
        assert len(phone.packets) == before
        phone.report()
        assert len(phone.packets) == before + 1

    run(test)


def test_more_spare_packets_the_more_gets_lost():
    async def test(phone):
        await phone.start()
        for lost in (0, 100):
            for _ in range(10):
                await phone.link.send(frame(20000))
            phone.now += 1
            phone.report(lost=lost)
        assert phone.link.loss > 0.2 and phone.link.video_part(1000) < 800
        before = len(phone.packets)
        await phone.link.send(frame(20000))
        assert len(phone.packets) - before > 20

    run(test)
