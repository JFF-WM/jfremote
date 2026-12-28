"""Tests: a game on the phone's own monitor (game_play), against a small fake jff."""

import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import game_play as gp  # noqa: E402
import jfremote_security as security  # noqa: E402
from game_library import Game  # noqa: E402
from jff_ipc import JffError  # noqa: E402


class FakeJff:
    def __init__(self):
        self.views, self.log, self.monitors, self.made, self.old = [], [], ["DP-1"], 0, False
        self.seats = False

    def open(self, number, app_id="game", output="TRANSIENT-0", width=1280, height=720, seat=None):
        self.views.insert(0, {
            **({"seat": seat} if self.seats else {}),
            "id": number, "app_id": app_id, "title": app_id, "output": output, "width": width,
            "height": height, "minimized": False, "fullscreen": False, "sticky": False,
            "maximized": False, "frozen": False, "focused": False,
        })  # fmt: skip
        if not seat:
            self.focus(number)

    def focused(self):
        return next((dict(v) for v in self.views if v["focused"]), None)

    def get(self, number):
        return next(v for v in self.views if v["id"] == number)

    def windows(self):
        return [dict(v) for v in self.views]

    def outputs(self):
        return [
            {"name": n, "x": 1920 * i, "y": 0, "width": 1920, "height": 1080}
            for i, n in enumerate(self.monitors)
        ]

    def cursor_position(self):
        return (1930, 5)

    def focus(self, number):
        for view in self.views:
            view["focused"] = view["id"] == number
        self.get(number)["frozen"] = False

    def unminimize(self, number):
        self.get(number)["minimized"] = False

    def toggle_freeze(self, number):
        self.log.append(f"freeze {number}")
        self.get(number)["frozen"] = not self.get(number)["frozen"]

    def request(self, line):
        word, *args = line.split()
        if "seat" in line and not self.seats:
            raise JffError("open-on takes MONITOR and NAME=VALUE or off")
        self.log.append(line)
        if word == "seat":
            return {"ok": True, "display": ":7"}
        if word == "focus":
            self.focus(int(args[0]))
        if line.startswith("output create"):
            if "hdr=" in line and self.old:
                raise JffError(f'"{args[1]} {args[2]}" is not a size, use 1920x1080')
            self.monitors.append(f"TRANSIENT-{self.made}")
            self.made += 1
            return {"output": self.monitors[-1], "hdr": "hdr=" in line}
        if line.startswith("output remove"):
            self.monitors.remove(args[1])
            for view in self.views:
                if view["output"] == args[1]:
                    view["output"] = "DP-1"
        if word == "open-on" and self.old:
            raise JffError(f'"{args[0]}" is not a window id')
        if word == "move-to-monitor":
            self.get(int(args[1]))["output"] = args[0]
        if word in ("sticky", "unsticky"):
            self.get(int(args[0]))["sticky"] = word == "sticky"
        if word in ("fullscreen", "minimize"):
            self.get(int(args[0]))[{"minimize": "minimized"}.get(word, word)] = True
        return {"ok": True}


def game(key="a", command=("run", "it now"), **more):
    return Game(key=key, name=key.upper(), store="PC", command=list(command), **more)


@pytest.fixture
def seated(world, monkeypatch):
    world[0].seats = True
    monkeypatch.setattr(gp, "x_display", lambda jff, seat: jff.request(f"seat {seat} x11")["display"])
    return world


STEAM = ("steam", "steam://rungameid/620")


@pytest.fixture
def world(tmp_path):
    jff, alive = FakeJff(), set()
    plays = gp.GamePlays(
        jff, tmp_path / "plays.json", delay=0.05, alive=lambda marks: bool(alive & set(marks))
    )
    return jff, plays, alive


def test_starts_marked_on_its_own_monitor(world):
    jff, plays, _ = world
    it = game(folder="/games/my game")
    play = plays.enter("phone", it, 2400, 1081)
    assert jff.log == [
        "output create 2400x1080",
        f"open-on TRANSIENT-0 JFREMOTE_GAME={it.id}",
        f"spawn-sh cd '/games/my game' && env JFREMOTE_GAME={it.id} run 'it now'",
    ]
    assert plays.front(play) is None and not plays.owns("phone", 5)
    jff.open(5)
    assert plays.front(play)["id"] == 5
    assert plays.owns("phone", 5) and not plays.owns("other", 5)
    assert jff.get(5)["fullscreen"] and jff.get(5)["sticky"]


def test_a_phone_with_hdr_gets_an_hdr_monitor(world):
    jff, plays, _ = world
    it = game()
    play = plays.enter("phone", it, 1280, 720, hdr=800)
    assert play.hdr and jff.log[0] == "output create 1280x720 hdr=800"
    assert jff.log[-1] == (
        f"spawn-sh env JFREMOTE_GAME={it.id} PROTON_ENABLE_WAYLAND=1 PROTON_ENABLE_HDR=1 "
        "DXVK_HDR=1 WAYLANDDRV_PRIMARY_MONITOR=TRANSIENT-0 run 'it now'"
    )
    assert plays.enter("phone", it, 1280, 720, hdr=800) is play
    assert not plays.enter("phone", it, 1280, 720).hdr  # it changed its mind


def test_the_monitor_is_as_fast_as_the_phone(world):
    jff, plays, _ = world
    play = plays.enter("phone", game(), 1280, 720, hdr=800, fps=120)
    assert jff.log[0] == "output create 1280x720 fps=120 hdr=800"
    assert plays.enter("phone", game(), 1280, 720, hdr=800, fps=120) is play
    assert plays.enter("phone", game(), 1280, 720, fps=120) is not play
    assert "output create 1280x720 fps=120" in jff.log


def test_surround_has_an_output_of_its_own(world):
    jff, plays, _ = world

    class Speakers:
        made = []

        def make(self, channels):
            self.made.append(channels)
            return "jfremote", 41

        def remove(self, name):
            self.made.remove(6)

    plays._speakers = Speakers()
    it = game()
    play = plays.enter("phone", it, 1280, 720, sound=6)
    assert jff.log[-1] == f"spawn-sh env JFREMOTE_GAME={it.id} PULSE_SINK=jfremote run 'it now'"
    jff.open(5)
    plays.front(play)
    assert plays.sink("phone", 5) == 41 and plays.sink("phone", 6) is plays.sink("tablet", 5) is None
    plays.leave(play)
    assert not Speakers.made
    plays.enter("phone", game("b"), 1280, 720)  # stereo is played as always
    assert not Speakers.made and "PULSE_SINK" not in jff.log[-1]


def test_hdr_with_an_older_jff_is_sdr(world):
    jff, plays, _ = world
    jff.old = True
    play = gp.Play("phone", game(), (1280, 720), hdr=800)
    plays._make_monitor(play)
    assert play.output == "TRANSIENT-0" and not play.hdr
    assert "PROTON" not in " ".join(jff.log)


def test_steam_games_are_known_by_steams_own_mark(world):
    jff, plays, _ = world
    plays.enter("phone", game(command=STEAM, steam_id=620), 1280, 720)
    assert "open-on TRANSIENT-0 SteamGameId=620" in jff.log


def test_leaving_freezes_and_playing_again_continues(world):
    jff, plays, _ = world
    it = game()
    play = plays.enter("phone", it, 1280, 720)
    jff.open(4, "launcher")
    jff.open(5)
    plays.front(play)
    plays.leave(play)
    assert jff.get(5)["frozen"] and jff.get(5)["minimized"] and not jff.get(5)["sticky"]
    assert jff.get(4)["minimized"] and jff.monitors == ["DP-1"]
    assert "move-cursor 1930 5" in jff.log and not plays._file.exists()
    assert plays.running_games([it, game("b")]) == {it.id}
    jff.log.clear()
    again = plays.enter("tablet", it, 800, 600)
    assert not any(line.startswith("spawn-sh") for line in jff.log)
    assert jff.get(5)["output"] == again.output == "TRANSIENT-1"
    assert plays.front(again)["id"] == 5 and not jff.get(5)["frozen"]


def test_a_blink_of_the_wifi_changes_nothing(world):
    import time

    jff, plays, _ = world
    it = game()
    play = plays.enter("phone", it, 1280, 720)
    jff.open(5)
    plays.release(play)
    assert plays.enter("phone", it, 1280, 720) is play
    time.sleep(0.15)
    assert "TRANSIENT-0" in jff.monitors and not jff.get(5)["frozen"]
    plays.release(play)
    time.sleep(0.15)
    assert jff.monitors == ["DP-1"] and jff.get(5)["frozen"]


def test_another_game_ends_the_first_and_a_game_has_one_phone(world):
    jff, plays, _ = world
    plays.enter("phone", game(), 1280, 720)
    with pytest.raises(JffError):
        plays.enter("tablet", game(), 1280, 720)
    plays.enter("phone", game("b"), 1280, 720)
    assert jff.monitors == ["DP-1", "TRANSIENT-1"]


def test_an_older_jff_leaves_no_monitor_behind(world):
    jff, plays, _ = world
    jff.old = True
    with pytest.raises(JffError, match="newer jff"):
        plays.enter("phone", game(), 1280, 720)
    assert jff.monitors == ["DP-1"]


def test_monitors_of_a_killed_server_go(world):
    jff, plays, _ = world
    plays.enter("phone", game(), 1280, 720)
    gp.GamePlays(jff, plays._file).start()
    assert jff.monitors == ["DP-1"] and not plays._file.exists()


def test_steam_itself_does_not_keep_a_game_going(world):
    jff, plays, alive = world
    it = game(command=STEAM, steam_id=620)
    play = plays.enter("phone", it, 1280, 720)
    alive |= {play.marks[0]}
    jff.open(3, "steam")
    assert plays.front(play)["id"] == 3
    alive |= {"SteamGameId=620"}
    play.looked = 0
    assert plays.front(play) is None  # the game is coming, not Steam's own window
    jff.open(4, "steam_app_620")
    assert plays.front(play)["id"] == 4
    alive -= {"SteamGameId=620"}
    jff.views = [v for v in jff.views if v["id"] == 3]
    play.looked = 0
    assert plays.over(play) is None
    play.alive -= gp.QUIET_S + 1
    assert plays.over(play) == ""
    assert not gp.SHARED.match("steam_app_620") and gp.SHARED.match("steam")


def test_a_game_that_never_shows_up(world):
    _, plays, alive = world
    play = plays.enter("phone", game(), 1280, 720)
    assert plays.over(play) is None
    play.alive -= gp.OPEN_S + 1
    assert plays.over(play) == "A did not start"
    alive |= set(play.marks)
    play.looked = 0
    assert plays.over(play) is None
    play.shown -= gp.START_S + 1
    assert plays.over(play) == "A opened no window"


def test_running_reads_the_environment(tmp_path):
    (tmp_path / "12").mkdir()
    (tmp_path / "12" / "environ").write_bytes(b"A=1\0JFREMOTE_GAME=ab\0")
    (tmp_path / "13").mkdir()
    assert gp.running(["JFREMOTE_GAME=ab"], tmp_path)
    assert not gp.running(["JFREMOTE_GAME=a"], tmp_path)


class FakeConn:
    video, hdr = "h264", False

    def __init__(self, view_id):
        import queue

        self.info, self.frames = {"width": view_id}, queue.Queue()
        self.frames.put((b"frame%d" % view_id, 1))

    def read_frame(self):
        frame = self.frames.get()
        if frame is None:
            raise OSError
        return frame

    def close(self):
        self.frames.put(None)


def test_the_phone_sees_the_window_in_front(world, monkeypatch):
    jff, plays, _ = world
    monkeypatch.setattr(gp, "LOOK_S", 0.01)
    play = plays.enter("phone", game(), 1280, 720)
    sent = []

    async def send(message):
        sent.append(message)

    async def follow(_):
        pass

    async def until(what):
        for _ in range(500):
            if what in sent:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"no {what}: {sent}")

    async def go():
        with ThreadPoolExecutor(4) as pool:
            show = gp.Show(plays, play, send, FakeConn, follow, lambda: True, pool)
            run = asyncio.ensure_future(show.run())
            await until({"waiting": "A"})
            jff.open(1, "launcher")
            await until(b"frame1")
            jff.open(2)
            await until(b"frame2")
            jff.get(2)["pointer_locked"] = True
            await until({"pointer_locked": True})
            jff.get(2)["pointer_locked"] = False
            await until({"pointer_locked": False})
            jff.views.clear()
            play.alive -= 100
            why = await asyncio.wait_for(run, 5)
            show = gp.Show(plays, play, send, FakeConn, follow, lambda: False, pool)
            return why, await asyncio.wait_for(show.run(), 5)

    why, refused = asyncio.run(go())
    assert why == "" and refused is None
    shown = [m["window"]["id"] for m in sent if isinstance(m, dict) and "window" in m]
    assert shown == [1, 2]
    assert len([m for m in sent if isinstance(m, dict) and "pointer_locked" in m]) == 2  # nothing from an older jff
    json.dumps([m for m in sent if isinstance(m, dict)])


def test_the_cursor_is_told_when_it_changes(monkeypatch):
    monkeypatch.setattr(gp, "CURSOR_S", 0)
    arrow = {"width": 1, "height": 1, "hot_x": 0, "hot_y": 0, "scale": 3.0, "rgba": "AAAAAA=="}
    asked, sent = [], []
    answers = [
        {"ok": True, "number": 1, "same": False, "hidden": False, **arrow},
        {"ok": True, "number": 1, "same": True},
        JffError("could not draw it"),
        {"ok": True, "number": 2, "same": False, "hidden": True},
        JffError('unknown command "cursor-image"'),
    ]

    class Jff:
        def request(self, line):
            asked.append(line)
            answer = answers[len(asked) - 1]
            if isinstance(answer, JffError):
                raise answer
            return answer

    async def send(message):
        sent.append(message)

    asyncio.run(gp.tell_cursor(Jff(), send))
    assert sent == [{"cursor": arrow}, {"cursor": None}]
    assert asked == ["cursor-image", *["cursor-image 1"] * 3, "cursor-image 2"]


def test_playing_needs_the_menu():
    assert security.needs_menu("/ws/play/abc")
    assert not security.needs_menu("/ws/player")


class FakeMain:
    def __init__(self, log):
        self.log = log

    def hold(self):
        self.log.append("hold")

    def let_go(self):
        self.log.append("let go")


def test_the_monitor_is_the_main_one_until_the_game_is_up(tmp_path, monkeypatch):
    jff = FakeJff()

    def main(output, display):
        jff.log.append(f"main {output}")
        return [FakeMain(jff.log)]

    plays = gp.GamePlays(jff, tmp_path / "plays.json", alive=lambda marks: False, main=main)
    play = plays.enter("phone", game(), 2400, 1080)
    assert jff.log.index("main TRANSIENT-0") < len(jff.log) - 1  # before it is started
    assert jff.log[-1].startswith("spawn-sh")
    plays.front(play)
    assert jff.log[-1] == "hold"
    jff.open(5)
    plays.front(play)
    monkeypatch.setattr(gp, "MAIN_S", 0.0)
    jff.log.clear()
    plays.front(play)
    assert "hold" not in jff.log
    plays.leave(play)
    assert jff.log.index("let go") < jff.log.index("output remove TRANSIENT-0")


def test_a_game_starts_without_an_x_server(tmp_path):
    from x11_primary import primaries

    jff = FakeJff()
    plays = gp.GamePlays(
        jff, tmp_path / "plays.json", main=lambda output, need: primaries(output, displays=[])
    )
    plays.enter("phone", game(), 2400, 1080)
    assert jff.log[-1].startswith("spawn-sh")


def closing(jff, listens=True):
    """The windows go when they are asked to, unless they do not listen. A frozen one cannot."""

    def close(number):
        jff.log.append(f"close {number}")
        if listens and not jff.get(number)["frozen"]:
            jff.views = [v for v in jff.views if v["id"] != number]

    def toggle(number):
        jff.log.append(f"freeze {number}")
        jff.get(number)["frozen"] = not jff.get(number)["frozen"]

    jff.close, jff.toggle_freeze = close, toggle


def test_closes_the_game_that_is_played(world):
    jff, plays, _ = world
    closing(jff)
    it = game()
    play = plays.enter("phone", it, 1280, 720)
    jff.open(5)
    plays.front(play)
    assert plays.close("phone", it, wait=0.5)
    assert not jff.views and jff.log[-1] == "close 5"
    play.shown -= 2
    assert plays.over(play) == ""  # at once, not after QUIET_S


def test_closes_a_game_that_was_left_frozen(world):
    jff, plays, _ = world
    closing(jff)
    it = game()
    play = plays.enter("phone", it, 1280, 720)
    jff.open(5)
    plays.front(play)
    plays.leave(play)
    assert jff.get(5)["frozen"] and jff.get(5)["minimized"]
    assert plays.close("phone", it, wait=0.5)
    assert not jff.views and plays.running_games([it]) == set()


def test_two_windows_of_a_frozen_game_thaw_once(world):
    jff, plays, _ = world
    closing(jff)
    jff.open(5, "steam_app_620")
    jff.open(6, "steam_app_620")
    for view in jff.views:
        view["frozen"] = True

    def toggle(number):  # one process
        for view in jff.views:
            view["frozen"] = not view["frozen"]

    jff.toggle_freeze = toggle
    assert plays.close("phone", game(command=STEAM, steam_id=620), wait=0.5)
    assert not jff.views


def test_a_game_that_does_not_listen_is_forced(world, monkeypatch):
    jff, plays, _ = world
    closing(jff, listens=False)
    it, ended = game(command=STEAM, steam_id=620), []
    jff.open(4, "steam")
    jff.open(5, "steam_app_620")
    assert not plays.close("phone", it, wait=0.2)

    def end(pids):
        ended.extend(pids)
        jff.views = [v for v in jff.views if v["id"] != 5]

    monkeypatch.setattr(gp, "processes", lambda marks: iter([77] if marks == ["SteamGameId=620"] else []))
    monkeypatch.setattr(gp, "end", end)
    assert plays.close("phone", it, force=True, wait=0.5)
    assert ended == [77] and [v["id"] for v in jff.views] == [4]


def test_a_game_on_another_phone_stays(world):
    jff, plays, _ = world
    closing(jff)
    it = game()
    plays.enter("phone", it, 1280, 720)
    jff.open(5)
    with pytest.raises(JffError):
        plays.close("other", it, wait=0.1)
    assert jff.views


def test_ends_a_process_that_ignores_it():
    import os
    import subprocess

    marked = {**os.environ, "SteamGameId": "987654"}
    code = "import signal,time; signal.signal(15, signal.SIG_IGN); print(1, flush=True); time.sleep(60)"
    child = subprocess.Popen([sys.executable, "-c", code], env=marked, stdout=subprocess.PIPE)
    child.stdout.readline()
    assert list(gp.processes(["SteamGameId=987654"])) == [child.pid]
    assert gp.end([child.pid, os.getpid(), 1], wait=0.2) == 1
    assert child.wait(5) == -9


def test_whose_window_it_is(monkeypatch):
    assert gp.owners({"pid": 1}) == [] and gp.owners({}) == []
    monkeypatch.setattr(gp, "is_x11_bridge", lambda pid: pid == 9)
    assert gp.owners({"pid": 5}) == [5]
    monkeypatch.setattr(gp, "x11_pids_of_window", lambda *a: [7])
    assert gp.owners({"pid": 9, "app_id": "a"}) == [7]
    monkeypatch.setattr(gp, "x11_pids_of_window", lambda *a: [7, 8])
    assert gp.owners({"pid": 9, "app_id": "a"}) == []


def test_a_game_gets_a_seat_of_its_own(seated):
    jff, plays, _ = seated
    jff.open(1, output="DP-1")
    it = game()
    play = plays.enter("phone", it, 1280, 720)
    assert f"open-on TRANSIENT-0 JFREMOTE_GAME={it.id} seat=player1" in jff.log
    assert jff.log[-1] == (
        f"spawn-sh env JFREMOTE_GAME={it.id} JFF_SEAT=player1 DISPLAY=:7 run 'it now'"
    )
    assert plays.hand("phone") is None  # no window yet: a launcher may be on the PC's
    jff.open(5, seat="player1")
    jff.open(6, app_id="launcher")  # has the focus of the PC
    assert plays.front(play)["id"] == 5
    assert plays.hand("phone").name == "player1"
    assert plays.hand("phone") is plays.hand("phone")
    plays.release(play)
    assert plays.hand("phone") is None


def test_two_phones_have_two_seats_and_a_game_keeps_its_own(seated):
    jff, plays, _ = seated
    first = plays.enter("a", game("a"), 1280, 720)
    second = plays.enter("b", game("b"), 1280, 720)
    assert (first.seat, second.seat) == ("player1", "player2")
    jff.open(5, seat="player1", output=first.output)
    jff.open(6, seat="player2", output=second.output)
    plays.front(first)
    plays.leave(first)
    assert plays.enter("c", game("c"), 1280, 720).seat == "player3"  # the first still runs
    assert plays.enter("a", game("a"), 1280, 720).seat == "player1"


def test_coming_back_leaves_the_focus_of_the_pc_alone(seated):
    jff, plays, _ = seated
    jff.open(1, output="DP-1")
    play = plays.enter("phone", game(), 1280, 720)
    jff.open(5, seat="player1")
    plays.front(play)
    plays.leave(play)
    assert jff.get(5)["frozen"] and jff.get(5)["minimized"] and jff.focused()["id"] == 1
    play = plays.enter("phone", game(), 1280, 720)
    view = jff.get(5)
    assert not view["frozen"] and not view["minimized"] and view["output"] == play.output
    assert jff.focused()["id"] == 1


def test_a_running_steam_gives_the_seat_through_the_mark(seated):
    jff, plays, _ = seated
    play = plays.enter("phone", game(command=STEAM, steam_id="620"), 1280, 720)
    assert "open-on TRANSIENT-0 SteamGameId=620 seat=player1" in jff.log
    assert "JFF_SEAT" not in jff.log[-1] and "DISPLAY" not in jff.log[-1]
    jff.open(5, app_id="steam_app_620")  # without the launch option
    assert plays.front(play)["id"] == 5 and plays.hand("phone") is None


def test_an_older_jff_has_no_seats(world):
    jff, plays, _ = world
    play = plays.enter("phone", game(), 1280, 720)
    jff.open(5)
    plays.front(play)
    assert play.seat is None and plays.hand("phone") is None and "JFF_SEAT" not in jff.log[-1]


def test_the_cursor_is_that_of_the_game(monkeypatch):
    monkeypatch.setattr(gp, "CURSOR_S", 0)
    asked, sent = [], []

    class Hand:
        name = "player1"

    hands = [None, None, *[Hand()] * 2]

    class Jff:
        def request(self, line):
            asked.append(line)
            return {"number": len(asked), "hidden": True}

    async def send(message):
        sent.append(message)
        if len(sent) == 4:
            raise asyncio.CancelledError

    async def go():
        hand = iter(hands)
        try:
            await gp.tell_cursor(Jff(), send, hand=lambda: next(hand))
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert asked == [
        "cursor-image", "cursor-image 1", "seat player1 cursor-image", "seat player1 cursor-image 3",
    ]  # fmt: skip
