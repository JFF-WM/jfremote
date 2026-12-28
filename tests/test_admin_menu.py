"""Tests: the admin page's menu endpoint (needs quart; skipped without it)."""

import asyncio
import json
import socket
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("quart")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jfremote_admin as admin  # noqa: E402
import jfremote_security as sec  # noqa: E402

PORT = 5001


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("JFREMOTE_STATE_DIR", str(tmp_path))
    tmp_path.chmod(0o700)
    now = time.time()
    device = {
        "id": "aaaa1111",
        "name": "Pixel",
        "token_hash": sec.hash_token("t"),
        "permissions": sec.CONTROL,
        "allowed_outputs": [],
        "created": now,
        "last_seen": now,
        "last_ip": "",
    }
    (tmp_path / "devices.json").write_text(json.dumps({"devices": [device]}))
    site = admin.AdminSite(sec.DeviceStore(tmp_path), {}, 5000, PORT)
    site.sessions["sid"] = "csrf"
    return site


def call(site, method, path, body=None):
    async def go():
        client = site.app.test_client()
        client.set_cookie("localhost", admin.COOKIE, "sid")
        response = await client.open(
            path,
            method=method,
            json=body,
            headers={"Host": f"127.0.0.1:{PORT}", "X-Admin-Csrf": "csrf"},
            scope_base={"client": ("127.0.0.1", 43210)},  # the guard only lets this PC in
        )
        return response.status_code, await response.get_json()

    return asyncio.run(go())


def test_devices_list_shows_the_menu_off_by_default(site):
    status, data = call(site, "GET", "/api/devices")
    assert status == 200
    assert data["devices"][0]["menu"] is False
    assert "token_hash" not in data["devices"][0]


def test_menu_can_be_turned_on_and_off(site):
    status, data = call(site, "POST", "/api/devices/aaaa1111/menu", {"allowed": True})
    assert (status, data["device"]["menu"]) == (200, True)
    assert sec.menu_allowed(site.store.get("aaaa1111"))
    status, data = call(site, "POST", "/api/devices/aaaa1111/menu", {"allowed": False})
    assert (status, data["device"]["menu"]) == (200, False)
    assert not sec.menu_allowed(site.store.get("aaaa1111"))


@pytest.mark.parametrize("body", [None, {}, {"allowed": "yes"}, {"allowed": 1}])
def test_menu_endpoint_wants_a_boolean(site, body):
    status, _ = call(site, "POST", "/api/devices/aaaa1111/menu", body)
    assert status == 400
    assert not sec.menu_allowed(site.store.get("aaaa1111"))


def test_unknown_device_is_404(site):
    status, _ = call(site, "POST", "/api/devices/nope/menu", {"allowed": True})
    assert status == 404


def test_page_has_the_menu_column(site):
    assert "<th>Menu</th>" in admin.PAGE
    assert "/menu" in admin.PAGE


def test_a_browser_is_paired_with_the_menu(site):
    status, opened = call(site, "POST", "/api/pair", {"menu": True, "host": "10.0.0.2"})
    assert status == 200
    code = opened["code"].replace("-", "")
    status, _ = sec.handle_pair(
        site.store, sec.AttemptLimiter(), "10.0.0.9", {"code": code, "name": "Firefox"}
    )
    assert status == 200
    status, done = call(site, "GET", "/api/pair")
    assert (done["state"], done["device"]["menu"]) == ("paired", True)


def test_a_second_server_leaves_the_link_of_the_first(site):
    async def go():
        with socket.create_server(("127.0.0.1", 0)) as first:
            site.port = first.getsockname()[1]
            await admin.run(site, asyncio.Event())

    link = sec.admin_info_path()
    link.write_text(json.dumps({"pid": 1, "url": "http://127.0.0.1:5001/"}))
    asyncio.run(go())
    site.remove_info()
    assert json.loads(link.read_text())["pid"] == 1
    site.write_info()
    site.remove_info()
    assert not link.exists()
