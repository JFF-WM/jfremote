"""Tests: a window on the phone's own screen and back (phone_screen), against a small fake jff."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import phone_screen as ps  # noqa: E402
from jff_ipc import JffError  # noqa: E402


class FakeJff:
    def __init__(self, scales=True, **window):
        self.view = {
            "id": 7, "output": "DP-1", "width": 800, "height": 600, "maximized": False,
            "fullscreen": False, "minimized": False, "sticky": False, "container": None,
        } | window  # fmt: skip
        self.scales, self.log, self.made, self.outputs, self.fail = scales, [], 0, {"DP-1"}, None

    def windows(self):
        return [dict(self.view)] if self.view else []

    def cursor_position(self):
        return (10.4, 20)

    def focus(self, _):
        self.log.append("focus 7")

    def unminimize(self, _):
        self.view["minimized"] = False

    def request(self, line):
        self.log.append(line)
        word, *args = line.split()
        if self.fail and line.startswith(self.fail):
            raise JffError("no")
        if line.startswith("output create"):
            name = f"TRANSIENT-{self.made}"
            self.made += 1
            self.outputs.add(name)
            return {"output": name}
        if line.startswith("output remove"):
            self.outputs.discard(args[1])
        if word == "output-scale":
            return {"scale": float(args[1]) if self.scales else 1}
        if word == "move-to-monitor":
            self.view["output"] = args[0]
        if word in ("maximize", "unmaximize"):
            self.view.update(maximized=word == "maximize", width=1200 if word == "maximize" else 800)
        if word in ("sticky", "unsticky"):
            self.view["sticky"] = word == "sticky"
        if word in ("fullscreen", "unfullscreen"):
            self.view["fullscreen"] = word == "fullscreen"
        if word == "minimize":
            self.view["minimized"] = True
        return {"ok": True}


def make(tmp_path, jff, delay=60):
    return ps.PhoneScreens(jff, tmp_path / "s.json", delay)


def test_a_fast_phone_gets_a_fast_monitor(tmp_path):
    jff = FakeJff()
    make(tmp_path, jff).show("a", 7, 1920, 1080, 1, full=True, fps=120)
    assert "output create 1920x1080 fps=120" in jff.log
    # an older jff refuses it
    jff = FakeJff()
    jff.fail = "output create 1920x1080 fps"
    make(tmp_path, jff).show("a", 7, 1920, 1080, 1, full=True, fps=120)
    assert "output create 1920x1080" in jff.log and jff.view["output"] == "TRANSIENT-0"


def test_it_goes_to_the_phone_and_comes_back_as_it_was(tmp_path):
    jff = FakeJff()
    before = dict(jff.view)
    screens = make(tmp_path, jff)
    screens.show("a", 7, 2401, 1080, 2)
    assert "output create 2400x1080" in jff.log
    assert jff.view["output"] == "TRANSIENT-0" and jff.view["maximized"] and jff.view["sticky"]
    assert jff.log[-1] == "move-cursor 10 20"
    assert screens.owns("a", 7) and not screens.owns("b", 7)
    screens.shutdown()
    assert jff.view == before
    assert jff.outputs == {"DP-1"}
    assert not (tmp_path / "s.json").exists()


@pytest.mark.parametrize("state", ["maximized", "fullscreen", "minimized", "sticky"])
def test_each_state_is_put_back(tmp_path, state):
    jff = FakeJff(**{state: True})
    screens = make(tmp_path, jff)
    screens.show("a", 7, 2400, 1080, 2)
    assert not jff.view["fullscreen"] and not jff.view["minimized"]
    screens.shutdown()
    assert jff.view[state]


def test_a_jff_that_cannot_scale_gets_a_smaller_monitor(tmp_path):
    jff = FakeJff(scales=False)
    make(tmp_path, jff).show("a", 7, 2400, 1080, 2)
    assert "output create 1200x540" in jff.log
    assert jff.outputs == {"DP-1", "TRANSIENT-1"}


def test_a_short_break_leaves_the_window_there(tmp_path):
    jff = FakeJff()
    screens = make(tmp_path, jff)
    screens.show("a", 7, 2400, 1080, 2)
    screens.release("a")
    screens.show("a", 7, 2400, 1080, 2)
    assert jff.made == 1 and not screens._timers


def test_the_new_socket_may_come_before_the_old_one_goes(tmp_path):
    screens = make(tmp_path, FakeJff())
    screens.show("a", 7, 2400, 1080, 2)
    screens.show("a", 7, 2400, 1080, 2)
    screens.release("a")
    assert not screens._timers and screens.owns("a", 7)
    screens.release("a")
    assert screens._timers
    screens.shutdown()


def test_the_delay_ends_it(tmp_path):
    jff = FakeJff()
    screens = make(tmp_path, jff, delay=0.02)
    screens.show("a", 7, 2400, 1080, 2)
    screens.release("a")
    ps.time.sleep(0.2)
    assert jff.view["output"] == "DP-1" and not screens.owns("a", 7)


def test_a_failed_move_leaves_no_monitor_behind(tmp_path):
    jff = FakeJff()
    jff.fail = "move-to-monitor"
    screens = make(tmp_path, jff)
    with pytest.raises(JffError):
        screens.show("a", 7, 2400, 1080, 2)
    assert jff.outputs == {"DP-1"} and not screens.owns("a", 7)


def test_a_killed_server_puts_it_back_on_the_next_start(tmp_path):
    jff = FakeJff()
    make(tmp_path, jff).show("a", 7, 2400, 1080, 2)
    make(tmp_path, jff).start()
    assert jff.view["output"] == "DP-1" and jff.outputs == {"DP-1"}
    assert not (tmp_path / "s.json").exists()


def test_a_closed_window_only_loses_its_monitor(tmp_path):
    jff = FakeJff()
    screens = make(tmp_path, jff)
    screens.show("a", 7, 2400, 1080, 2)
    jff.view = None
    screens.shutdown()
    assert jff.outputs == {"DP-1"}


def test_what_cannot_be_sent(tmp_path):
    with pytest.raises(JffError):
        make(tmp_path, FakeJff(container={"id": 1})).show("a", 7, 2400, 1080, 2)
    screens = make(tmp_path, FakeJff())
    with pytest.raises(JffError):
        screens.show("a", 8, 2400, 1080, 2)
    screens.show("a", 7, 2400, 1080, 2)
    with pytest.raises(JffError):
        screens.show("b", 7, 2400, 1080, 2)


@pytest.mark.parametrize("was", [False, True])
def test_a_game_goes_fullscreen_and_comes_back(tmp_path, was):
    jff = FakeJff(fullscreen=was)
    before = {k: v for k, v in jff.view.items() if k != "width"}
    screens = make(tmp_path, jff)
    screens.show("a", 7, 1920, 864, 1, full=True)
    assert jff.view["fullscreen"] and "maximize 7" not in jff.log
    assert "output create 1920x864" in jff.log
    screens.shutdown()
    assert {k: v for k, v in jff.view.items() if k != "width"} == before


@pytest.mark.parametrize("at, back", [((3000, 300), "10 20"), ((50, 60), "50 60")])
def test_the_pointer_does_not_stay_on_the_phones_screen(tmp_path, at, back):
    jff = FakeJff(x=100, y=100)
    screens = make(tmp_path, jff)
    screens.show("a", 7, 2400, 1080, 2)
    jff.view.update(x=2560, y=0)
    jff.cursor_position = lambda: at
    screens.shutdown()
    assert jff.log[-1] == f"move-cursor {back}"
