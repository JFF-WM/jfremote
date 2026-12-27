"""jfremote as a systemd service of the user: `jfremote.py service on|off` and `jfremote.py restart`."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from jff_ipc import JffError, socket_path

UNIT = "jfremote.service"
SERVER = Path(__file__).resolve().parent / "jfremote.py"


def unit_path():
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(config) / "systemd/user" / UNIT


def quoted(word):
    """One word of a unit file."""
    word = str(word).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{word}"'


def unit_text(python, server, path):
    run = f"{quoted(python)} {quoted(server).replace('$', '$$')}"
    return f"""\
# Made by `jfremote.py service on`, which writes it again.
[Unit]
Description=jfremote, the PC's side of jfconnect

[Service]
Type=exec
# it starts with the login, jff can come later
ExecStartPre={run} service wait
ExecStart={run}
Environment=PYTHONUNBUFFERED=1 {quoted("PATH=" + path)}
Restart=always
RestartSec=3
TimeoutStartSec=infinity
TimeoutStopSec=15
# what was opened from the phone stays open when jfremote restarts
KillMode=process

[Install]
WantedBy=default.target
"""


def systemctl(*words, quiet=False):
    try:
        return subprocess.run(["systemctl", "--user", *words], capture_output=quiet, text=True)
    except FileNotFoundError:
        sys.exit("There is no systemctl here: this needs systemd")


def active():
    return systemctl("is-active", "--quiet", UNIT, quiet=True).returncode == 0


def answers(port):
    try:
        socket.create_connection(("127.0.0.1", port), 0.5).close()
        return True
    except OSError:
        return False


def turn_on(port):
    if not active() and answers(port):
        print(f"jfremote already runs (port {port} is taken): stop that one first, with Ctrl+C in its terminal")
        return 1
    path = unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit_text(sys.executable, SERVER, os.environ.get("PATH", os.defpath)))
    for words in (("daemon-reload",), ("enable", UNIT), ("restart", "--no-block", UNIT)):
        if (code := systemctl(*words).returncode) != 0:
            return code
    for _ in range(40):
        if answers(port):
            print("jfremote runs, and starts with every login")
            return 0
        time.sleep(0.25)
    print(f"jfremote did not start yet, see why: journalctl --user -u {UNIT} -e")
    return 1


def turn_off():
    if not unit_path().exists():
        print("jfremote is no service")
        return 0
    code = systemctl("disable", "--now", UNIT).returncode
    unit_path().unlink()
    systemctl("daemon-reload")
    print("jfremote stopped, and does not start by itself any more")
    return code


def restart():
    if not unit_path().exists():
        print(f"jfremote is no service yet: {sys.executable} {SERVER} service on")
        return 1
    return systemctl("restart", UNIT).returncode


def session_ready(environment):
    """Whether jff is there, and told systemd (`systemctl show-environment`) its Wayland socket."""
    names = dict(line.split("=", 1) for line in environment.splitlines() if "=" in line)
    display = names.get("WAYLAND_DISPLAY")
    if not display:
        return False
    if not Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", display).is_socket():
        return False  # of an earlier session
    try:
        socket_path()
    except JffError:
        return False
    return True


def wait():
    while not session_ready(systemctl("show-environment", quiet=True).stdout):
        time.sleep(1)
    return 0
