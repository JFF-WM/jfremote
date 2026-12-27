"""Gaming Mode's bitrate follows the link to the phone.

The kernel says how much of what was sent has not reached the phone yet. A keyframe fills that for
a moment, a link that is too slow never empties it: then the bitrate goes below what arrives, and
comes back in steps once the link has been clear for a while.
"""

import collections
import itertools
import os
import socket
import stat
import struct

SAMPLE_S = 0.05  # between two looks at the socket
WINDOW_S = 0.6  # video that waits all this time is a queue, not a big frame
QUEUE_MS = 120  # waiting time that is too much
AWAY_S = 2.0  # a link that was away for a moment and has much to catch up on is not slow
DRAIN_S = 1.5  # after a cut, before the next one
FLOOR_KBPS = 1500
HOLD_S = 3.0  # a clear link before the bitrate goes up
PROBE_S = 10.0  # the same to go past what was too much before, doubled each time it still is
PROBE_MAX_S = 60.0
STEP_UP = 1.4
LOSS = 0.08  # of the packets, over UDP, a link that has too much to do
BACKLOG_MS = 400  # video the kernel may keep, what comes after waits in jff, which skips it

# linux/tcp.h: an option the socket module has only since Python 3.13, and the parts of tcp_info read here
_TCP_NOTSENT_LOWAT = 25
_TCPI_SND_MSS, _TCPI_UNACKED, _TCPI_ACKED = 16, 24, 120
_TCPI_NOTSENT, _TCPI_MIN_RTT, _TCPI_SIZE = 144, 148, 152


class PhoneSocket:
    """The TCP connection to a phone, as the kernel sees it. The web server keeps it to itself, so
    it is found by the phone's address and port."""

    def __init__(self, sock):
        self._sock = sock

    @classmethod
    def find(cls, client):
        """The connection from `client` (`(address, port)`), None when there is none."""
        try:
            wanted = (str(client[0]).removeprefix("::ffff:"), int(client[1]))
            fds = [int(name) for name in os.listdir("/proc/self/fd")]
        except (OSError, TypeError, ValueError, IndexError):
            return None
        for fd in fds:
            sock = None
            try:
                if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                    continue
                sock = socket.socket(fileno=os.dup(fd))
                if (
                    sock.type == socket.SOCK_STREAM
                    and sock.family in (socket.AF_INET, socket.AF_INET6)
                    and (sock.getpeername()[0].removeprefix("::ffff:"), sock.getpeername()[1])
                    == wanted
                ):
                    found, sock = cls(sock), None
                    return found if found.read() else None
            except OSError:
                continue
            finally:
                if sock is not None:
                    sock.close()
        return None

    def read(self):
        """`(bytes that arrived so far, bytes on their way, shortest round trip in ms)`, or None."""
        try:
            info = self._sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, _TCPI_SIZE)
        except OSError:
            return None
        if len(info) < _TCPI_SIZE:
            return None

        def u32(at):
            return struct.unpack_from("=I", info, at)[0]

        acked = struct.unpack_from("=Q", info, _TCPI_ACKED)[0]
        waiting = u32(_TCPI_NOTSENT) + u32(_TCPI_UNACKED) * u32(_TCPI_SND_MSS)
        return acked, waiting, u32(_TCPI_MIN_RTT) / 1000

    def limit_backlog(self, kbps):
        """Keep little old video in the kernel: it could hold many seconds of it."""
        try:
            self._sock.setsockopt(
                socket.IPPROTO_TCP,
                _TCP_NOTSENT_LOWAT,
                max(65536, int(kbps * BACKLOG_MS / 8)),
            )
        except OSError:
            pass

    def close(self):
        self._sock.close()


class RateControl:
    """Picks the bitrate from what `PhoneSocket.read` says. Has no clock and no socket itself."""

    def __init__(self, kbps):
        self.ceiling = self.kbps = kbps
        self.floor = min(FLOOR_KBPS, kbps)
        self._samples = collections.deque()
        self._probe = PROBE_S
        self._limit = None  # what arrived when the link was last too slow
        self._clear_since = None
        self._queued_since = None
        self._cut_at = self._raised_at = float("-inf")
        self._cut_queue = 0.0

    def _queue(self, now):
        """`(waiting time in ms, kbps that arrive, whether they came all along)` over the window, None
        when it says nothing."""
        while len(self._samples) > 1 and self._samples[1][0] <= now - WINDOW_S:
            self._samples.popleft()
        first, last = self._samples[0], self._samples[-1]
        span = last[0] - first[0]
        if span < WINDOW_S * 0.9:
            return None
        standing = min(waiting for _, _, waiting, _ in self._samples)
        if not standing:
            return 0.0, 0.0, True
        arrived = (last[1] - first[1]) * 8 / span / 1000
        if arrived < 100:
            return None  # the link is away: that says nothing about its speed
        third = [0, 0, 0]
        for (_, before, _, _), (at, acked, _, _) in itertools.pairwise(self._samples):
            third[min(2, int((at - first[0]) / span * 3))] += acked - before
        steady = min(third) * 6 >= last[1] - first[1]
        return max(0.0, standing * 8 / arrived - last[3]), arrived, steady

    def restart(self):
        """The video takes another way now."""
        self._samples.clear()

    def update(self, now, acked, waiting, min_rtt_ms, loss=0.0):
        """One look at the socket. The new bitrate, None when it stays. `loss`: the part of the packets
        that did not arrive, which TCP keeps to itself."""
        self._samples.append((now, acked, waiting, min_rtt_ms))
        seen = self._queue(now)
        if seen is None:
            return None
        queue, arrived, steady = seen
        if loss > LOSS and queue <= QUEUE_MS:
            # packets that wait too long at the access point are dropped: the queue never shows
            first, last = self._samples[0], self._samples[-1]
            queue = QUEUE_MS + 1
            arrived = min(self.kbps, (last[1] - first[1]) * 8 / (last[0] - first[0]) / 1000)
        if queue > QUEUE_MS:
            self._clear_since = None
            if self._queued_since is None:
                self._queued_since = now
            if not steady and now - self._queued_since < AWAY_S:
                return None
            draining = now - self._cut_at < DRAIN_S or (
                queue < self._cut_queue * 0.7 and now - self._cut_at < 3 * DRAIN_S
            )
            if draining or self.kbps <= self.floor:
                return None
            if self._limit is not None and now - self._raised_at < PROBE_S:
                self._probe = min(self._probe * 2, PROBE_MAX_S)
            self._limit = arrived
            self._cut_at, self._cut_queue = now, queue
            # the longer the queue, the more room it needs to drain
            target = arrived * (0.8 if queue < 400 else 0.6)
            self.kbps = max(self.floor, int(min(target, self.kbps * 0.85)))
            return self.kbps
        self._queued_since = None
        if queue > QUEUE_MS / 2:
            self._clear_since = None
            return None
        if self._clear_since is None:
            self._clear_since = now
        clear = now - max(self._clear_since, self._raised_at)
        if self._limit is not None and self.kbps > self._limit and clear > PROBE_S:
            self._limit, self._probe = None, PROBE_S  # it takes more now
        if self.kbps >= self.ceiling:
            return None
        wanted = min(self.ceiling, int(self.kbps * STEP_UP))
        if self._limit is not None:
            safe = int(self._limit * 0.85)
            if self.kbps < safe:
                wanted = min(wanted, safe)
            elif clear < self._probe:
                return None
        if clear < HOLD_S:
            return None
        self._raised_at = now
        self.kbps = wanted
        return self.kbps
