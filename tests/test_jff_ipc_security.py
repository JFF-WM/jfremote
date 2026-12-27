"""Tests: jfremote only talks to a jff (and jfshell) that runs as the same user."""

import json
import os
import socket
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jff_ipc  # noqa: E402
from jff_ipc import (  # noqa: E402
    Jff,
    JffError,
    UntrustedPeerError,
    WindowStreamConn,
    connect_unix,
    socket_path,
    verify_peer,
)


class FakeJff:
    """A unix socket server that records what it is sent and answers with `reply` lines."""

    def __init__(self, path, replies=(), frames=(), turns=()):
        self.path = str(path)
        self.received = []
        self._replies = list(replies)
        self._frames = list(frames)
        self._turns = list(turns)  # one reply for each connection instead
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(self.path)
        os.chmod(self.path, 0o600)
        self._server.listen(8)
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            conn.settimeout(2)
            data = b""
            try:
                while b"\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            except OSError:
                pass
            self.received.append(data)
            if not data:
                return
            for reply in [self._turns.pop(0)] if self._turns else self._replies:
                conn.sendall(reply if isinstance(reply, bytes) else reply.encode())
            for frame in self._frames:
                conn.sendall(frame)

    def close(self):
        self._stop = True
        try:
            self._server.close()
        except OSError:
            pass


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    # unix socket paths are short: pytest's tmp_path can be too long, so use a short dir
    short = (
        Path(os.environ.get("TMPDIR", "/tmp"))
        / f"jfr{os.getpid()}{id(tmp_path) % 9999}"
    )
    short.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short))
    monkeypatch.delenv("JFF_SOCKET", raising=False)
    servers = []
    yield short, servers
    for server in servers:
        server.close()
    for f in short.glob("*"):
        f.unlink()
    short.rmdir()


def as_other_user(monkeypatch):
    monkeypatch.setattr(jff_ipc.os, "geteuid", lambda: os.getuid() + 1)


def test_a_socket_of_this_user_is_accepted(runtime):
    short, servers = runtime
    servers.append(FakeJff(short / "jff.wayland-1.sock", replies=['{"ok":true}\n']))
    conn = connect_unix(str(short / "jff.wayland-1.sock"))
    verify_peer(conn)  # does not raise
    conn.close()


def test_a_socket_of_another_user_is_refused_before_anything_is_sent(
    runtime, monkeypatch
):
    short, servers = runtime
    fake = FakeJff(short / "jff.wayland-1.sock", replies=['{"ok":true}\n'])
    servers.append(fake)
    as_other_user(monkeypatch)

    with pytest.raises(UntrustedPeerError):
        connect_unix(fake.path)
    # an OSError, so every existing `except OSError` keeps working
    assert issubclass(UntrustedPeerError, OSError)

    # and a request through the normal API sends nothing to it
    with pytest.raises(JffError, match="cannot talk to jff"):
        Jff(path=fake.path).request("windows")
    assert all(data == b"" for data in fake.received), fake.received


def test_socket_path_skips_sockets_of_other_users(runtime, monkeypatch):
    short, servers = runtime
    servers.append(FakeJff(short / "jff.evil-0.sock", replies=['{"ok":true}\n']))
    servers.append(FakeJff(short / "jff.good-1.sock", replies=['{"ok":true}\n']))

    real_verify = jff_ipc.verify_peer

    def verify(sock, what="jff"):
        if "evil" in sock.getsockname() or "evil" in str(sock.getpeername()):
            raise UntrustedPeerError("not ours")
        real_verify(sock, what)

    monkeypatch.setattr(jff_ipc, "verify_peer", verify)
    assert socket_path().endswith("jff.good-1.sock")


def test_socket_path_says_when_only_foreign_sockets_exist(runtime, monkeypatch):
    short, servers = runtime
    servers.append(FakeJff(short / "jff.wayland-1.sock"))
    as_other_user(monkeypatch)
    with pytest.raises(JffError, match="other users"):
        socket_path()


def test_explicit_jff_socket_is_checked_too(runtime, monkeypatch):
    short, servers = runtime
    fake = FakeJff(short / "mine.sock", replies=['{"ok":true}\n'])
    servers.append(fake)
    monkeypatch.setenv("JFF_SOCKET", fake.path)
    as_other_user(monkeypatch)
    with pytest.raises(JffError, match="cannot talk to jff"):
        Jff().request("windows")


def test_window_stream_is_always_the_ipc_form_and_reads_frames(runtime):
    short, servers = runtime
    header = (
        (4).to_bytes(4, "big")  # length
        + (1).to_bytes(4, "big")  # keyframe
        + (64).to_bytes(2, "big")
        + (48).to_bytes(2, "big")
        + (0).to_bytes(8, "big")
    )
    fake = FakeJff(
        short / "jff.wayland-1.sock",
        replies=[json.dumps({"ok": True, "width": 64, "height": 48, "fps": 60}) + "\n"],
        frames=[header + b"\x00\x00\x00\x01"],
    )
    servers.append(fake)

    stream = WindowStreamConn(7, fps=60, bitrate_kbps=4000, max_size=(640, 480))
    try:
        frame, flags = stream.read_frame()
    finally:
        stream.close()
    assert flags == 1 and frame.endswith(b"\x00\x00\x00\x01")

    line = fake.received[-1].decode()
    words = line.split()
    # jff's `ws=` stream is a network server with its own token: jfremote must never ask for one,
    # it relays the framed IPC stream over its own pinned-TLS, paired-device connection
    assert words[:3] == ["window-stream", "7", "format=framed"]
    assert not any(w.startswith(("ws=", "token=", "detach")) for w in words), words


def test_window_stream_asks_for_what_the_phone_decodes(runtime):
    short, servers = runtime
    fake = FakeJff(
        short / "jff.wayland-1.sock",
        turns=[
            '{"ok":true,"video":"hevc"}\n',
            '{"ok":false,"error":"unknown stream option \\"video\\""}\n',
            '{"ok":true}\n',
            '{"ok":false,"error":"no window with id 7"}\n',
        ],
    )
    servers.append(fake)

    def asked():  # it also connects without a word, to see whose socket it is
        return [line for line in fake.received if line]

    stream = WindowStreamConn(7, video=("av1", "hevc", "h264"))
    stream.close()
    assert stream.video == "hevc"
    assert asked()[-1].split()[-1] == b"video=av1,hevc,h264"

    # an older jff is asked again without it
    stream = WindowStreamConn(7, video=("hevc", "h264"))
    stream.close()
    assert stream.video == "h264"
    assert b"video=" in asked()[-2] and b"video=" not in asked()[-1]

    with pytest.raises(JffError, match="no window"):
        WindowStreamConn(7, video=("hevc", "h264"))
    assert len(asked()) == 4


def test_window_stream_in_hdr(runtime):
    short, servers = runtime
    old = '{"ok":false,"error":"unknown stream option \\"%s\\""}\n'
    fake = FakeJff(
        short / "jff.wayland-1.sock",
        turns=[
            '{"ok":true,"video":"hevc","hdr":true}\n',
            old % "hdr",
            '{"ok":true,"video":"hevc"}\n',
            old % "video",
            old % "video",
            '{"ok":true}\n',
        ],
    )
    servers.append(fake)

    def ask():
        stream = WindowStreamConn(7, video=("hevc", "h264"), hdr=True)
        stream.close()
        return stream.video, stream.hdr

    assert ask() == ("hevc", True)
    asked = [line for line in fake.received if line]
    assert asked[-1].split()[-2:] == [b"video=hevc,h264", b"hdr=on"]
    assert ask() == ("hevc", False)  # a jff that knows no HDR
    assert ask() == ("h264", False)  # one that only knows H.264


def test_window_stream_refuses_a_foreign_jff_without_crashing(runtime, monkeypatch):
    short, servers = runtime
    fake = FakeJff(short / "jff.wayland-1.sock", replies=['{"ok":true}\n'])
    servers.append(fake)
    as_other_user(monkeypatch)
    # found by searching: the foreign socket is skipped and the reason is given
    with pytest.raises(JffError, match="other users"):
        WindowStreamConn(7)
    # named explicitly: refused on connect, and close() copes with a connection that never existed
    with pytest.raises(JffError, match="cannot talk to jff"):
        WindowStreamConn(7, path=fake.path)
    assert all(data == b"" for data in fake.received)


def test_connect_unix_names_what_it_refused(runtime, monkeypatch):
    short, servers = runtime
    fake = FakeJff(short / "jfshell.sock")
    servers.append(fake)
    as_other_user(monkeypatch)
    with pytest.raises(UntrustedPeerError, match="jfshell"):
        connect_unix(fake.path, timeout=1.0, what="jfshell")


def test_window_stream_asks_for_a_keyframe():
    ours, jffs = socket.socketpair()
    stream = WindowStreamConn.__new__(WindowStreamConn)
    stream._conn = ours
    stream.request_keyframe()
    assert jffs.recv(16) == b"idr\n"
    jffs.close()
    stream.request_keyframe()  # jff went away: no error
    stream.close()
