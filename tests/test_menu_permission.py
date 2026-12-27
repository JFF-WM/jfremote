"""Tests: the per-phone menu permission (off by default) in jfremote_security."""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jfremote_security as sec  # noqa: E402

TOKEN = "secret-token"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("JFREMOTE_STATE_DIR", str(tmp_path))
    (tmp_path).chmod(0o700)
    now = time.time()
    legacy = {  # paired before the menu permission existed: no "menu" key
        "id": "aaaa1111",
        "name": "Old phone",
        "token_hash": sec.hash_token(TOKEN),
        "permissions": sec.CONTROL,
        "allowed_outputs": [],
        "created": now,
        "last_seen": now,
        "last_ip": "",
    }
    (tmp_path / "devices.json").write_text(json.dumps({"devices": [legacy]}))
    return sec.DeviceStore(tmp_path)


def request(store, path, method="GET", token=TOKEN):
    headers = {"Authorization": f"Bearer {token}"}
    return sec.check_request(
        store, sec.AttemptLimiter(), headers, "192.168.1.9", method, path
    )


def test_legacy_device_has_no_menu(store):
    assert store.all()[0]["menu"] is False
    assert not sec.menu_allowed(store.get("aaaa1111"))


def test_new_device_has_no_menu(store):
    devices = {}
    device, _token = store._new_device(devices, "New", sec.CONTROL, "10.0.0.5")
    assert device["menu"] is False


@pytest.mark.parametrize(
    "path",
    [
        "/api/menu",
        "/api/apps",
        "/api/steam",
        "/scripts",
        "/launch_app",
        "/api/monitors",
        "/api/monitors/DP-1/off",
    ],
)
def test_menu_routes_are_refused_while_the_menu_is_off(store, path):
    device, failure = request(store, path, "POST" if path == "/launch_app" else "GET")
    assert device is None
    assert failure[0] == 403
    assert "menu" in failure[1]


@pytest.mark.parametrize(
    "path", ["/api/windows", "/ws", "/ws/windows", "/api/windows/3/focus", "/pair-x"]
)
def test_other_routes_do_not_need_the_menu(store, path):
    device, failure = request(store, path)
    assert failure is None
    assert device["id"] == "aaaa1111"


def test_menu_routes_open_once_the_menu_is_on(store):
    store.set_menu_access("aaaa1111", True)
    for path in ("/api/menu", "/api/apps", "/api/steam", "/scripts", "/api/monitors/x/on"):
        device, failure = request(store, path)
        assert failure is None, path
        assert device["id"] == "aaaa1111"


def test_turning_the_menu_off_again_closes_it(store):
    store.set_menu_access("aaaa1111", True)
    store.set_menu_access("aaaa1111", False)
    _device, failure = request(store, "/api/menu")
    assert failure[0] == 403


def test_view_only_phone_stays_view_only_even_with_the_menu(store):
    store.set_permissions("aaaa1111", sec.VIEW)
    store.set_menu_access("aaaa1111", True)
    _device, failure = request(store, "/api/menu")
    assert failure[0] == 403
    assert "view only" in failure[1]


def test_set_menu_access_wants_a_real_boolean(store):
    for bad in ("on", 1, None):
        with pytest.raises(ValueError):
            store.set_menu_access("aaaa1111", bad)


def test_menu_flag_survives_a_reload_from_disk(store, tmp_path):
    store.set_menu_access("aaaa1111", True)
    assert sec.DeviceStore(tmp_path).get("aaaa1111")["menu"] is True


def test_menu_allowed_is_strict():
    assert sec.menu_allowed({"menu": True})
    for device in (None, {}, {"menu": False}, {"menu": "yes"}, {"menu": 1}):
        assert not sec.menu_allowed(device)


def test_websocket_menu_commands():
    assert sec.MENU_COMMANDS == {
        "execute_script",
        "open_steam_game",
        "open_url",
        "open_custom_url",
        "get_clipboard",
    }
    assert "set_clipboard" not in sec.MENU_COMMANDS  # also used outside the menu


def test_a_code_can_come_with_the_menu(store):
    code, _ = store.start_pairing(menu=True)
    device, _token = store.pair_device(code, "Firefox on Linux", "10.0.0.5")
    assert device["menu"] is True and sec.menu_allowed(store.get(device["id"]))
    code, _ = store.start_pairing()
    assert store.pair_device(code, "Phone", "10.0.0.5")[0]["menu"] is False
    code, _ = store.start_pairing(sec.VIEW, menu=True)
    assert store.pair_device(code, "Watcher", "10.0.0.5")[0]["menu"] is False
