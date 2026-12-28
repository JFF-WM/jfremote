"""Makes a monitor the main one for X11 apps, as `xrandr --output NAME --primary` does.

A game starts as big as the main monitor. xwayland-satellite makes that the one with the focused
window, which is still a monitor of the PC while a game for the phone starts.
"""

import struct
import time

from jfremote_audio import X11Conn, X11Error, x11_displays

READY_S = 1.0  # a new monitor takes a moment to reach the X server


class Primary:
    """One monitor on one X server."""

    def __init__(self, conn, output):
        self._conn = conn
        self._randr = conn.query_extension("RANDR")
        if self._randr is None:
            raise X11Error("the X server has no RANDR")
        self._ask(0, 1, 5)  # QueryVersion: the server only does what the client knows
        self._output = self._find(output)
        if self._output is None:
            raise X11Error(f"the X server has no monitor {output}")
        self._before = self._now()

    def _request(self, number, *args):
        return struct.pack(f"<BBH{len(args)}I", self._randr, number, 1 + len(args), *args)

    def _ask(self, number, *args):
        return self._conn.call(self._request(number, *args))

    def _find(self, name):
        head, data = self._ask(25, self._conn.root)  # GetScreenResourcesCurrent
        stamp, crtcs, outputs = struct.unpack_from("<IHH", head, 12)
        for output in struct.unpack_from(f"<{outputs}I", data, 4 * crtcs):
            head, info = self._ask(9, output, stamp)  # GetOutputInfo
            crtcs_of, modes = struct.unpack_from("<HH", head, 26)
            clones, length = struct.unpack_from("<HH", info)
            at = 4 + 4 * (crtcs_of + modes + clones)
            if info[at : at + length] == name.encode():
                return output
        return None

    def _now(self):
        return struct.unpack_from("<I", self._ask(31, self._conn.root)[0], 8)[0]

    def _set(self, output):
        # it has no reply: the question after it tells whether it went well
        self._conn.sock.sendall(self._request(30, self._conn.root, output))
        return self._now()

    def hold(self):
        """Make it the main one, again when something changed that."""
        if self._now() != self._output:
            self._set(self._output)

    def let_go(self):
        """Put back what was there before."""
        try:
            if self._now() == self._output:
                self._set(self._before)
        except (OSError, X11Error):
            pass  # that monitor or the X server is gone
        self._conn.close()


def primaries(output, need=None, displays=None):
    """A `Primary` for every X server that shows the monitor `output`. Waits a little for the first,
    and for the one of `need`. Blocking."""
    displays = list(x11_displays() if displays is None else displays)
    found = []
    end = time.monotonic() + READY_S
    while displays and (not found or need in displays) and time.monotonic() < end:
        for display in list(displays):
            conn = None
            try:
                conn = X11Conn(display)
                found.append(Primary(conn, output))
                displays.remove(display)
            except (OSError, X11Error, struct.error):
                if conn is not None:
                    conn.close()
        if not found or need in displays:
            time.sleep(0.05)
    return found
