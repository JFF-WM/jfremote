"""Tests: the page for browsers: who may use it (the cookie), and what it holds down."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import game_play as gp  # noqa: E402
import jfremote_security as security  # noqa: E402
import web_screen  # noqa: E402
from game_library import Game  # noqa: E402
from test_game_play import FakeJff  # noqa: E402

HERE = {"Host": "192.168.1.5:5000", "Origin": "https://192.168.1.5:5000"}


@pytest.fixture
def paired(tmp_path, monkeypatch):
    monkeypatch.setenv("JFREMOTE_STATE_DIR", str(tmp_path))
    store = security.DeviceStore()
    code, _ = store.start_pairing()
    device, token = store.pair_device(code, "browser", "1.2.3.4")
    store.set_menu_access(device["id"], True)

    def ask(method, path, headers):
        cookie = {"Cookie": f"other=1; {security.COOKIE}={token}"}
        limiter = security.AttemptLimiter()
        found, failure = security.check_request(
            store, limiter, headers | cookie, "1.2.3.4", method, path
        )
        return found["id"] == device["id"] if found else failure[0]

    return ask


def test_the_cookie_of_a_paired_browser_works(paired):
    assert paired("GET", "/api/games", {}) is True
    assert paired("GET", "/ws/screen", HERE) is True
    assert paired("POST", "/launch_app", HERE) is True


@pytest.mark.parametrize("origin", [None, "https://evil.example", "http://192.168.1.5:5000", "null"])
def test_another_page_cannot_use_the_cookie(paired, origin):
    headers = {"Host": HERE["Host"]} | ({"Origin": origin} if origin else {})
    assert paired("GET", "/ws", headers) == 403
    assert paired("GET", "/ws/screen", headers) == 403
    assert paired("POST", "/launch_app", headers) == 403


def test_what_a_browser_asks_by_itself_is_no_failed_attempt():
    for path in ("/", "/web/session", "/favicon.ico"):
        assert security.required_permission("GET", path) is None
    assert security.required_permission("POST", "/") == security.CONTROL
    assert security.needs_menu("/ws/screen")


def test_the_code_can_be_typed(tmp_path, monkeypatch):
    monkeypatch.setenv("JFREMOTE_STATE_DIR", str(tmp_path))
    code, _ = security.DeviceStore().start_pairing()
    assert len(code) == 10 and set(code) <= set(security.CODE_LETTERS)
    assert security.typed_code("ABCDEFGHJK") == "ABCDE-FGHJK"


class Keys:
    def __init__(self):
        self.log = []

    def key(self, name, down):
        self.log.append((name, down))

    def click(self, button, action):
        self.log.append((button, action))


def test_nothing_stays_held_when_the_browser_goes():
    keys = Keys()
    held = web_screen.Held(keys)
    held.key("KeyW", True)
    held.key("KeyA", True)
    held.key("KeyA", False)
    held.key("Nonsense", True)
    held.key("KeyB", False)  # was never down
    held.button(0, True)
    keys.log.clear()
    held.release()
    held.release()
    assert keys.log == [("KEY_W", False), ("BTN_LEFT", "release")]
    with pytest.raises(ValueError):
        held.button(9, True)


def test_the_keys_are_ones_the_kernel_has():
    ecodes = pytest.importorskip("evdev").ecodes.ecodes
    assert not [name for name in web_screen.KEYS.values() if name not in ecodes]


@pytest.fixture
def desk(tmp_path):
    jff = FakeJff()
    plays = gp.GamePlays(jff, tmp_path / "plays.json", alive=lambda marks: False)
    game = Game(key="screen:x", name="Screen", store="PC", command=[])
    return jff, plays, plays.enter("x", game, 1280, 720, 1.5)


def test_an_empty_screen_starts_nothing(desk):
    jff, _, play = desk
    assert "output-scale TRANSIENT-0 1.5" in jff.log
    assert not any(line.startswith("spawn") for line in jff.log)
    assert play.area == (1920, 0, 1920, 1080)


def test_apps_open_on_it_and_stay_as_they_are(desk):
    jff, plays, play = desk
    plays.open(play, "org.app.Editor")
    assert jff.log[-1] == f"spawn-sh env {play.marks[0]} gtk-launch org.app.Editor"
    jff.open(5, "org.app.Editor")
    assert plays.front(play)["id"] == 5 and not jff.get(5)["fullscreen"]
    plays.leave(play)
    assert jff.get(5)["minimized"] and not jff.get(5)["frozen"]


def test_an_app_that_ran_already_brings_its_new_window(desk):
    jff, plays, play = desk
    jff.open(3, "firefox", output="DP-1")
    plays.open(play, "firefox")
    jff.open(4, "kitty", output="DP-1")
    jff.open(6, "firefox", output="DP-1")
    plays.front(play)
    assert [jff.get(n)["output"] for n in (3, 4, 6)] == ["DP-1", "DP-1", "TRANSIENT-0"]


def test_the_window_of_an_application():
    assert gp.same_app("org.kde.dolphin", "org.kde.dolphin")
    assert gp.same_app("org.kde.kate", "kate") and gp.same_app("Code", "code")
    assert not gp.same_app("firefox", "") and not gp.same_app("fire", "firefox")
