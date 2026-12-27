"""Tests: Gaming Mode's bitrate follows the link (stream_rate), over a link made of arithmetic."""

import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stream_rate import FLOOR_KBPS, SAMPLE_S, PhoneSocket, RateControl  # noqa: E402


def play(link, seconds, kbps=10000, rtt=5.0, rate=None):
    """Runs a stream over `link(t)` kbps. `(control, changes, longest queue in ms of the end)`."""
    rate = rate or RateControl(kbps)
    acked = waiting = 0.0
    changes, late = [], []
    for step in range(int(seconds / SAMPLE_S)):
        now = step * SAMPLE_S
        frame = 4 if step % 100 == 0 else 1  # a keyframe every 5 s
        waiting += rate.kbps * 125 * SAMPLE_S * frame
        waiting = min(waiting, 1_200_000)  # the kernel is full then, and jff skips frames
        gone = min(waiting, link(now) * 125 * SAMPLE_S)
        waiting, acked = waiting - gone, acked + gone
        on_the_way = rate.kbps * 125 * rtt / 1000
        wanted = rate.update(now, int(acked), int(waiting + on_the_way), rtt)
        if wanted is not None:
            changes.append((round(now, 1), wanted))
        if now > seconds - 5:
            late.append(waiting * 8 / max(1, link(now)))
    return rate, changes, max(late)


@pytest.mark.parametrize("rtt", [2.0, 20.0, 150.0])
def test_a_good_link_is_left_alone(rtt):
    assert play(lambda t: 60000, 120, rtt=rtt)[1] == []


def test_a_moment_without_wifi_is_not_a_slow_link():
    assert play(lambda t: 0 if 10 < t < 11 else 60000, 40)[1] == []
    assert play(lambda t: 0 if 10 < t < 18 else 60000, 40)[1] == []


@pytest.mark.parametrize("slow", [6000, 3000])
def test_a_slow_link_gets_what_it_takes(slow):
    rate, changes, queue = play(lambda t: 60000 if t < 10 else slow, 60)
    assert 10 < changes[0][0] < 13
    assert rate.kbps < slow * 1.3
    assert queue < 700


def test_the_bitrate_comes_back():
    rate, changes, _ = play(lambda t: 4000 if 10 < t < 30 else 60000, 100)
    assert min(kbps for _, kbps in changes) < 4000
    assert rate.kbps == rate.ceiling == 10000


def test_it_stops_at_the_floor():
    assert play(lambda t: 500, 30)[0].kbps == FLOOR_KBPS
    assert play(lambda t: 300, 30, kbps=800)[0].kbps == 800


def test_the_socket_of_a_phone_is_found_and_read():
    server = socket.create_server(("127.0.0.1", 0))
    phone = socket.create_connection(server.getsockname())
    ours, client = server.accept()
    try:
        found = PhoneSocket.find(client)
        ours.sendall(b"x" * 5000)
        phone.recv(5000, socket.MSG_WAITALL)
        assert found.read()[0] >= 5000
        found.limit_backlog(8000)
        assert ours.getsockopt(socket.IPPROTO_TCP, 25) == 400000
        found.close()
        assert ours.fileno() >= 0 and ours.send(b"y") == 1  # the server's own is untouched
        assert PhoneSocket.find(("127.0.0.1", 1)) is None
        assert PhoneSocket.find(None) is None
    finally:
        for sock in (ours, phone, server):
            sock.close()


def test_packets_that_get_lost_cut_the_bitrate():
    rate, now, acked, cuts = RateControl(10000), 0.0, 0, []
    for step in range(60):
        now, acked = step * SAMPLE_S, acked + int(5000 * 125 * SAMPLE_S)
        cuts.append(rate.update(now, acked, 0, 5.0, loss=0.4 if step < 20 else 0.0))
    cuts = [kbps for kbps in cuts if kbps]
    assert len(cuts) == 1 and 3500 < cuts[0] < 4500


def test_a_few_lost_packets_do_not():
    rate = RateControl(10000)
    assert not any(rate.update(n * SAMPLE_S, n * 60000, 0, 5.0, loss=0.05) for n in range(100))
