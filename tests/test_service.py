"""Tests: jfremote as a systemd service (jfremote_service)."""

import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jfremote_service as service  # noqa: E402


@pytest.fixture
def systemd(monkeypatch, tmp_path):
    """No systemd: the commands it got, and whether the service runs."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    done, state = [], {"active": False}

    def systemctl(*words, quiet=False):
        if words[0] == "is-active":
            return subprocess.CompletedProcess(words, 0 if state["active"] else 3)
        done.append(words[0])
        return subprocess.CompletedProcess(words, 0)

    monkeypatch.setattr(service, "systemctl", systemctl)
    monkeypatch.setattr(service.time, "sleep", lambda s: None)
    return done, state


def test_on_restart_off(systemd, monkeypatch):
    done, state = systemd
    assert service.restart() == 1 and not done
    monkeypatch.setattr(service, "answers", lambda port: "restart" in done)
    assert service.turn_on(5000) == 0
    assert done == ["daemon-reload", "enable", "restart"]
    text = service.unit_path().read_text()
    assert f'ExecStart="{sys.executable}" "{service.SERVER}"\n' in text and "KillMode=process" in text
    state["active"] = True
    assert service.turn_on(5000) == 0  # again, after an update
    assert service.restart() == 0
    assert service.turn_off() == 0 and not service.unit_path().exists()


def test_one_that_runs_in_a_terminal_is_left_alone(systemd, monkeypatch, capsys):
    done, _ = systemd
    monkeypatch.setattr(service, "answers", lambda port: True)
    assert service.turn_on(5000) == 1 and not done
    assert not service.unit_path().exists() and "already runs" in capsys.readouterr().out


def test_it_waits_for_jff(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("JFF_SOCKET", raising=False)
    env = "LANG=C\nWAYLAND_DISPLAY=wayland-1\n"
    assert not service.session_ready("LANG=C\n") and not service.session_ready(env)
    wayland, jff = socket.socket(socket.AF_UNIX), socket.socket(socket.AF_UNIX)
    with wayland, jff:
        wayland.bind(str(tmp_path / "wayland-1"))
        assert not service.session_ready(env)
        jff.bind(str(tmp_path / "jff.1.sock"))
        jff.listen(4)
        assert service.session_ready(env)


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="no systemd")
def test_systemd_takes_the_unit(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    folder = tmp_path / "my 100% folder"
    folder.mkdir()
    python = folder / "python"
    python.symlink_to(sys.executable)
    unit = tmp_path / service.UNIT
    unit.write_text(service.unit_text(python, folder / "jfremote.py", "/usr/bin:/home/a b/bin"))
    done = subprocess.run(["systemd-analyze", "verify", "--user", str(unit)], capture_output=True, text=True)
    assert service.UNIT not in done.stderr, done.stderr
