"""Tests: finding the app behind an X11 window (xwayland-satellite) for the window's sound."""

import shutil
import socket
import struct
import sys
import tempfile
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jfremote_audio as audio  # noqa: E402

XRES = 130  # the major opcode the fake server gives X-Resource
ATOMS = {"_NET_WM_NAME": 300, "_NET_WM_PID": 301}
ROOT = 44


def pad4(n):
    return (n + 3) & ~3


def wm_class(instance, klass):
    return (8, f"{instance}\0{klass}\0".encode())


class FakeX:
    """Just enough of an X server for audio.X11Conn: setup, QueryTree, InternAtom, GetProperty,
    QueryExtension and X-Resource's ResQueryClientIds."""

    def __init__(self, tree, props, pids, number=9, clients=None):
        self.clients = clients or {}  # resource base of each connected client -> its pid
        self.tree = tree  # window -> children
        self.props = props  # (window, atom) -> (format, bytes)
        self.pids = pids  # window -> pid of its client
        self.dir = tempfile.mkdtemp(prefix="jfx11")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(f"{self.dir}/X{number}")
        self.sock.listen(4)
        threading.Thread(target=self.accept, daemon=True).start()

    def close(self):
        self.sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    @staticmethod
    def read(conn, n):
        out = b""
        while len(out) < n:
            chunk = conn.recv(n - len(out))
            if not chunk:
                raise EOFError
            out += chunk
        return out

    @staticmethod
    def reply(b1=0, body=b"", data=b""):
        head = bytes([1, b1]) + struct.pack("<HI", 1, len(data) // 4) + body.ljust(24, b"\0")
        return head + data

    def serve(self, conn):
        try:
            self.read(conn, 12)
            vendor = b"fake"
            data = bytearray(32 + pad4(len(vendor)) + 8 + 40)
            data[16:18] = struct.pack("<H", len(vendor))
            data[21] = 1  # one pixmap format
            data[32:36] = vendor
            data[ROOT : ROOT + 4] = struct.pack("<I", ROOT)
            conn.sendall(bytes([1, 0, 11, 0, 0, 0]) + struct.pack("<H", len(data) // 4) + bytes(data))
            while True:
                head = self.read(conn, 4)
                words = struct.unpack("<H", head[2:4])[0]
                req = head + self.read(conn, words * 4 - 4)
                conn.sendall(self.answer(req))
        except (EOFError, OSError):
            conn.close()

    def answer(self, req):
        op = req[0]
        if op == 98:  # QueryExtension
            present = struct.unpack("<H", req[4:6])[0] and req[8 : 8 + struct.unpack("<H", req[4:6])[0]] == b"X-Resource"
            return self.reply(body=bytes([1 if present else 0, XRES if present else 0]))
        if op == 16:  # InternAtom
            n = struct.unpack("<H", req[4:6])[0]
            return self.reply(body=struct.pack("<I", ATOMS.get(req[8 : 8 + n].decode(), 0)))
        if op == 15:  # QueryTree
            window = struct.unpack("<I", req[4:8])[0]
            kids = self.tree.get(window, [])
            body = struct.pack("<IIH", ROOT, 0, len(kids))
            return self.reply(body=body, data=struct.pack(f"<{len(kids)}I", *kids))
        if op == 20:  # GetProperty
            window, atom = struct.unpack("<II", req[4:12])
            if window not in self.pids and window != ROOT:
                return bytes([0, 3, 0, 0]) + bytes(6) + bytes([op]) + bytes(21)  # BadWindow
            fmt, value = self.props.get((window, atom), (0, b""))
            items = len(value) * 8 // fmt if fmt else 0
            body = struct.pack("<IIII", 0, 0, items, 0)
            return self.reply(b1=fmt, body=body, data=value.ljust(pad4(len(value)), b"\0"))
        if op == XRES and req[1] == 1:  # ResQueryClients: (base, mask) of the server, then each client
            bases = [0, *self.clients]
            data = b"".join(struct.pack("<II", b, 0x1FFFFF) for b in bases)
            return self.reply(body=struct.pack("<I", len(bases)), data=data)
        if op == XRES:  # ResQueryClientIds
            window = struct.unpack("<I", req[8:12])[0]
            pid = self.pids.get(window) or self.clients.get(window, 0)
            data = struct.pack("<IIII", window, audio.LOCAL_CLIENT_PID, 4, pid)
            return self.reply(body=struct.pack("<I", 1), data=data)
        raise AssertionError(f"request {op} not expected")


@pytest.fixture
def x():
    name = audio.ATOM_WM_CLASS, audio.ATOM_WM_NAME
    props = {
        # a game, directly under the root
        (100, name[0]): wm_class("game", "Game"),
        (100, ATOMS["_NET_WM_NAME"]): (8, b"My Game"),
        # a window the satellite made for itself: no WM_CLASS
        (101, name[1]): (8, b"clipboard"),
        # a frame without class holding another app's window
        (103, name[0]): wm_class("other", "Other"),
        (103, name[1]): (8, b"Other\tApp"),
    }
    server = FakeX(
        tree={ROOT: [100, 101, 102], 102: [103]},
        props=props,
        pids={100: 4242, 101: 7777, 102: 7777, 103: 5000},
    )
    yield server
    server.close()


def ask(x, app_id, title="", display=":9"):
    return audio.x11_window_pids(app_id, title, directory=x.dir, displays=[display])


def test_class_and_title_find_the_app_behind_the_window(x):
    assert ask(x, "Game", "My Game") == [4242]


def test_app_id_alone_is_enough_and_case_does_not_matter(x):
    assert ask(x, "GAME", "a title that has changed since") == [4242]
    assert ask(x, "game") == [4242]  # the instance matches as well as the class


def test_title_alone_is_the_last_resort(x):
    assert ask(x, "", "My Game") == [4242]
    assert ask(x, "unknown", "My Game") == [4242]


def test_window_inside_a_frame_and_control_characters_in_the_title(x):
    assert ask(x, "Other", "Other App") == [5000]  # the tab became a space


def test_the_class_beats_the_title_of_another_window(x):
    # "Game" matches window 100 by class; "Other App" is only the title of window 103
    assert ask(x, "Game", "Other App") == [4242]


def test_nothing_matches(x):
    assert ask(x, "nothing", "nowhere") == []


def test_the_bridge_itself_is_never_the_answer(x, monkeypatch):
    monkeypatch.setattr(audio, "process_name", lambda pid: "xwayland-satell" if pid == 4242 else "")
    assert ask(x, "Game", "My Game") == []


def test_a_display_that_cannot_be_reached_is_skipped(x):
    assert ask(x, "Game", "My Game", display=":77") == []
    assert audio.x11_window_pids("Game", directory=x.dir, displays=[":77", ":9"]) == [4242]
    assert audio.x11_window_pids("Game", directory=x.dir, displays=["wayland-0"]) == []


def test_without_x_resource_the_window_property_is_used(x, monkeypatch):
    x.props[(100, ATOMS["_NET_WM_PID"])] = (32, struct.pack("<I", 4343))
    monkeypatch.setattr(audio.X11Conn, "query_extension", lambda self, name: None)
    assert ask(x, "Game", "My Game") == [4343]


def test_displays_come_from_the_environment_and_the_sockets(tmp_path, monkeypatch):
    for name in ("X0", "X1", "X11", "notx", "X"):
        (tmp_path / name).touch()
    monkeypatch.setenv("DISPLAY", ":1")
    assert audio.x11_displays(str(tmp_path)) == [":1", ":0", ":11"]
    monkeypatch.delenv("DISPLAY")
    assert audio.x11_displays(str(tmp_path)) == [":0", ":1", ":11"]


def test_the_bridge_is_recognised_by_its_cut_off_name(monkeypatch):
    names = {1: "xwayland-satell", 2: "xwayland", 3: "firefox", 4: ""}
    monkeypatch.setattr(audio, "process_name", names.get)
    assert [audio.is_x11_bridge(p) for p in (1, 2, 3, 4)] == [True, True, False, False]


def test_sink_inputs_are_matched_through_any_of_the_pids(monkeypatch):
    parents = {30: 20, 20: 10, 10: 1, 50: 40, 40: 1}
    monkeypatch.setattr(audio, "parent_of", lambda pid: parents.get(pid, 0))

    def sink(index, pid, corked=False):
        return {"index": index, "corked": corked, "properties": {"application.process.id": str(pid)}}

    inputs = [sink(1, 30), sink(2, 50), sink(3, 99), sink(4, 30, corked=True)]
    assert audio.matching(inputs, [10]) == [1]  # the game plays from a child of the pid
    assert audio.matching(inputs, [10, 40]) == [1, 2]
    assert audio.matching(inputs, 40) == [2]  # a single pid still works
    assert audio.matching(inputs, []) == []
    assert audio.matching(inputs, [0]) == []


def test_every_client_of_a_nested_xwayland_is_the_windows(monkeypatch):
    server = FakeX(tree={ROOT: []}, props={}, pids={}, number=2, clients={0x200000: 4242, 0x400000: 5000, 0x600000: 4242})
    try:
        assert audio.x11_client_pids(":2", directory=server.dir) == [4242, 5000]
        monkeypatch.setattr(audio, "process_name", lambda pid: "xwayland-satell" if pid == 5000 else "")
        assert audio.x11_client_pids(":2", directory=server.dir) == [4242]  # never the bridge itself
        assert audio.x11_client_pids(":3", directory=server.dir) == []  # no such server
    finally:
        server.close()


def test_the_display_of_a_nested_xwayland_comes_from_its_command_line(monkeypatch, tmp_path):
    cmdline = tmp_path / "cmdline"
    cmdline.write_bytes(b"Xwayland\0:2\0-geometry\01920x1080\0-fullscreen\0-terminate\0")
    real_open = open
    monkeypatch.setattr("builtins.open", lambda path, *a, **k: real_open(cmdline if str(path).endswith("/cmdline") else path, *a, **k))
    monkeypatch.setattr(audio, "process_name", lambda pid: "xwayland")
    assert audio.xwayland_display(123) == ":2"
    monkeypatch.setattr(audio, "process_name", lambda pid: "xwayland-satell")
    assert audio.xwayland_display(123) is None  # the satellite's windows are found by class and title


def test_a_nested_xwayland_window_uses_the_clients_and_any_other_the_class(monkeypatch):
    calls = []
    monkeypatch.setattr(audio, "xwayland_display", lambda pid: ":2" if pid == 10 else None)
    monkeypatch.setattr(audio, "x11_client_pids", lambda d: calls.append(("clients", d)) or [7])
    monkeypatch.setattr(audio, "x11_window_pids", lambda a, t: calls.append(("window", a, t)) or [8])
    assert audio.x11_pids_of_window(10, "org.freedesktop.Xwayland", "Xwayland on :2") == [7]
    assert audio.x11_pids_of_window(11, "Game", "My Game") == [8]
    assert calls == [("clients", ":2"), ("window", "Game", "My Game")]
