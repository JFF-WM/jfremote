"""The admin page: the paired phones and the pairing, in a browser on this PC.

A second small Quart app that jfremote starts next to the main one. It listens on 127.0.0.1 only
(`admin_port` in the ini, the server's port + 1 by default, 0 turns it off), on its own port, so a
phone can never reach it: not over the network, and not over Bluetooth either (the Bluetooth link
only forwards to the main port, and its phones come from 127.77.x.x, never from 127.0.0.1).

It shares the server's `DeviceStore`, so it does what `python jfremote.py devices|revoke|access|outputs|pair`
do, and a change shows at once in the running server.

Getting in: `python jfremote.py admin` opens a link with a token. The token works once and is then
swapped for a session cookie (HttpOnly, SameSite=Strict); the next link needs a new token. Every
request must come from 127.0.0.1 with this page's own Host (DNS rebinding) and Origin, and every
change also carries the session's CSRF token.
"""

import asyncio
import base64
import hmac
import io
import json
import os
import re
import secrets
import time

from quart import Quart, Response, jsonify, request

import jfremote_security as security
from jfremote_service import answers

COOKIE = "jfadmin"
MAX_SESSIONS = 8
LOG_LINES = 200
LOG_TAIL_BYTES = 64 * 1024
HOST_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,253}$")


def public_device(device):
    """What the page may see of a device: never its token hash."""
    keys = (
        "id",
        "name",
        "permissions",
        "allowed_outputs",
        "menu",
        "created",
        "last_seen",
        "last_ip",
    )
    out = {key: device.get(key) for key in keys}
    out["allowed_outputs"] = list(out.get("allowed_outputs") or [])
    out["menu"] = out.get("menu") is True
    return out


def tail_log(path, lines=LOG_LINES, max_bytes=LOG_TAIL_BYTES):
    """The last lines of auth.log (already made printable when they were written)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    text = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes:
        text = text[1:]  # the first line may be cut
    return text[-lines:]


def qr_data_uri(text):
    """The QR code as an SVG data URI, None when segno is not installed."""
    try:
        import segno

        buffer = io.BytesIO()
        segno.make(text, error="m").save(
            buffer, kind="svg", scale=6, border=2, dark="#1d2021", light="#ebdbb2"
        )
        return (
            "data:image/svg+xml;base64," + base64.b64encode(buffer.getvalue()).decode()
        )
    except Exception as e:
        print(f"admin: could not draw the QR code: {e}")
        return None


def _deny(status, message):
    return Response(
        message + "\n", status, {"Content-Type": "text/plain; charset=utf-8"}
    )


class AdminSite:
    def __init__(self, store, ini, server_port, port, control=None):
        self.store = store
        self.ini = ini
        self.server_port = server_port
        self.port = port
        self.control = control
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{host}" for host in self.hosts}
        self.token = secrets.token_urlsafe(32)  # the login link's, works once
        self.sessions = {}  # session id -> CSRF token
        self.pairing = None  # the pairing this page opened: code_hash, expires, permissions, before
        self.app = self._build()

    # the link `python jfremote.py admin` opens

    def write_info(self):
        info = {
            "pid": os.getpid(),
            "url": f"http://127.0.0.1:{self.port}/?token={self.token}",
        }
        security._write_private(security.admin_info_path(), json.dumps(info).encode())

    def remove_info(self):
        path = security.admin_info_path()
        try:
            if json.loads(path.read_text())["pid"] == os.getpid():  # else another server's
                path.unlink()
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def rotate(self):
        self.token = secrets.token_urlsafe(32)
        self.write_info()

    # sessions

    def session(self):
        sid = request.cookies.get(COOKIE)
        return sid if sid in self.sessions else None

    def _build(self):
        app = Quart("jfremote_admin", static_folder=None)
        app.config["MAX_CONTENT_LENGTH"] = 16 * 1024

        @app.before_request
        async def guard():
            if request.remote_addr != "127.0.0.1":
                return _deny(403, "this page is for this PC only")
            if request.headers.get("Host") not in self.hosts:
                return _deny(403, "unknown host")
            origin = request.headers.get("Origin")
            if origin is not None and origin not in self.origins:
                return _deny(403, "unknown origin")
            site = request.headers.get("Sec-Fetch-Site")
            if site not in (None, "same-origin", "none"):
                return _deny(403, "cross-site request")
            if request.path == "/" and request.method == "GET":
                return None  # the page decides: a login link, a session, or the notice
            sid = self.session()
            if sid is None:
                return _deny(401, "open the page with: python jfremote.py admin")
            if request.method != "GET":
                sent = request.headers.get("X-Admin-Csrf", "")
                if not hmac.compare_digest(sent.encode(), self.sessions[sid].encode()):
                    return _deny(403, "bad CSRF token")
            return None

        @app.after_request
        async def headers(response):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers.setdefault(
                "Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"
            )
            return response

        @app.route("/")
        async def index():
            supplied = request.args.get("token")
            if supplied is not None:
                if not hmac.compare_digest(supplied.encode(), self.token.encode()):
                    return _deny(
                        403,
                        "that link was used already, or is from an older run: "
                        "run python jfremote.py admin again",
                    )
                self.rotate()
                sid = secrets.token_urlsafe(32)
                while len(self.sessions) >= MAX_SESSIONS:
                    self.sessions.pop(next(iter(self.sessions)))
                self.sessions[sid] = secrets.token_urlsafe(24)
                security.log_event("admin page opened")
                response = Response(b"", 303, {"Location": "/"})
                response.set_cookie(
                    COOKIE, sid, httponly=True, samesite="Strict", path="/"
                )
                return response
            sid = self.session()
            if sid is None:
                return _deny(401, "open the page with: python jfremote.py admin")
            nonce = secrets.token_urlsafe(16)
            page = PAGE.replace("__NONCE__", nonce).replace(
                "__CSRF__", self.sessions[sid]
            )
            csp = (
                "default-src 'none'; img-src data:; connect-src 'self'; base-uri 'none'; "
                f"form-action 'none'; frame-ancestors 'none'; style-src 'nonce-{nonce}'; "
                f"script-src 'nonce-{nonce}'"
            )
            return Response(
                page,
                200,
                {
                    "Content-Type": "text/html; charset=utf-8",
                    "Content-Security-Policy": csp,
                },
            )

        @app.route("/api/devices")
        async def list_devices():
            return jsonify(
                {
                    "devices": [public_device(d) for d in self.store.all()],
                    "now": time.time(),
                }
            )

        @app.route("/api/devices/<device_id>/revoke", methods=["POST"])
        async def revoke(device_id):
            if self.store.get(device_id) is None:
                return jsonify({"error": "no such device"}), 404
            try:
                device = self.store.revoke(device_id)
            except ValueError as e:
                return jsonify({"error": str(e)}), 409
            if self.control is not None:
                self.control.kick_device(device_id)
            return jsonify({"revoked": public_device(device)})

        @app.route("/api/devices/<device_id>/access", methods=["POST"])
        async def access(device_id):
            data = await request.get_json(silent=True)
            level = data.get("level") if isinstance(data, dict) else None
            if level not in security.PERMISSIONS:
                return jsonify({"error": "level must be view or control"}), 400
            if self.store.get(device_id) is None:
                return jsonify({"error": "no such device"}), 404
            try:
                device = self.store.set_permissions(device_id, level)
            except ValueError as e:
                return jsonify({"error": str(e)}), 409
            return jsonify({"device": public_device(device)})

        @app.route("/api/devices/<device_id>/outputs", methods=["POST"])
        async def set_device_outputs(device_id):
            data = await request.get_json(silent=True)
            outputs = data.get("outputs") if isinstance(data, dict) else None
            if not isinstance(outputs, list):
                return jsonify({"error": "outputs must be a list"}), 400
            if self.store.get(device_id) is None:
                return jsonify({"error": "no such device"}), 404
            try:
                if self.control is not None:
                    device = await self.control.set_device_outputs(device_id, outputs)
                else:
                    device = self.store.set_allowed_outputs(device_id, outputs)
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            return jsonify({"device": public_device(device)})

        @app.route("/api/devices/<device_id>/menu", methods=["POST"])
        async def set_device_menu(device_id):
            data = await request.get_json(silent=True)
            allowed = data.get("allowed") if isinstance(data, dict) else None
            if not isinstance(allowed, bool):
                return jsonify({"error": "allowed must be true or false"}), 400
            if self.store.get(device_id) is None:
                return jsonify({"error": "no such device"}), 404
            try:
                device = self.store.set_menu_access(device_id, allowed)
            except ValueError as e:
                return jsonify({"error": str(e)}), 409
            return jsonify({"device": public_device(device)})

        @app.route("/api/outputs")
        async def list_all_outputs():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            loop = asyncio.get_running_loop()
            try:
                outputs = await loop.run_in_executor(
                    None, self.control.list_all_outputs
                )
            except Exception as e:
                return jsonify({"error": str(e)}), 502
            return jsonify({"outputs": outputs})

        @app.route("/api/pair", methods=["POST"])
        async def open_pairing():
            data = await request.get_json(silent=True)
            data = data if isinstance(data, dict) else {}
            permissions = (
                security.VIEW if data.get("view_only") is True else security.CONTROL
            )
            menu = data.get("menu") is True
            host = data.get("host") or None
            if host is not None and (
                not isinstance(host, str) or not HOST_RE.match(host)
            ):
                return jsonify({"error": "that is not an address"}), 400
            loop = asyncio.get_running_loop()
            try:
                info = await loop.run_in_executor(
                    None,
                    lambda: security.open_pairing(
                        self.store, self.ini, permissions, host, self.server_port, menu
                    ),
                )
            except security.PairingSetupError as e:
                return jsonify({"error": str(e)}), 400
            self.pairing = {
                "code_hash": security.hash_token(info["code"]),
                "expires": info["expires"],
                "permissions": permissions,
                "before": {d["id"] for d in self.store.all()},
            }
            security.log_event(
                f"admin opened a pairing ({permissions}{', menu' if menu else ''})"
            )
            return jsonify(
                {
                    "uri": info["uri"],
                    "code": security.typed_code(info["code"]),
                    "qr": await loop.run_in_executor(None, qr_data_uri, info["uri"]),
                    "expires": info["expires"],
                    "host": info["host"],
                    "port": info["port"],
                    "permissions": permissions,
                    "bluetooth": info["bt"],
                    "bluetooth_missing": info["bt_missing"],
                    "others": info["others"],
                }
            )

        @app.route("/api/pair")
        async def pairing_status():
            pairing = self.pairing
            if pairing is None:
                return jsonify({"state": "none"})
            pending = self.store.pending_pairing()
            if pending is not None and pending.get("code_hash") == pairing["code_hash"]:
                return jsonify({"state": "open", "expires": pairing["expires"]})
            self.pairing = None
            self.store.refresh(force=True)
            new = [d for d in self.store.all() if d["id"] not in pairing["before"]]
            if new:
                return jsonify({"state": "paired", "device": public_device(new[0])})
            expired = time.time() >= pairing["expires"]
            return jsonify({"state": "expired" if expired else "closed"})

        @app.route("/api/pair/cancel", methods=["POST"])
        async def cancel_pairing():
            pairing, self.pairing = self.pairing, None
            if pairing is not None:
                pending = self.store.pending_pairing()
                if (
                    pending is not None
                    and pending.get("code_hash") == pairing["code_hash"]
                ):
                    self.store.close_pairing()
                    security.log_event("admin cancelled the pairing")
            return jsonify({"state": "none"})

        @app.route("/api/log")
        async def log():
            return jsonify({"lines": tail_log(security.state_dir() / "auth.log")})

        @app.route("/api/status")
        async def status():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            loop = asyncio.get_running_loop()
            data = await loop.run_in_executor(None, self.control.status)
            return jsonify(data)

        @app.route("/api/pause", methods=["POST"])
        async def pause():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            data = await request.get_json(silent=True)
            paused = bool(data.get("paused")) if isinstance(data, dict) else True
            return jsonify(await self.control.set_paused(paused))

        @app.route("/api/restore", methods=["POST"])
        async def restore():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            return jsonify(await self.control.restore_desktop())

        @app.route("/api/sessions/<session_id>/kick", methods=["POST"])
        async def kick_session(session_id):
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            ok = self.control.kick_session(session_id)
            if not ok:
                return jsonify({"error": "session not found"}), 404
            return jsonify({"kicked": session_id})

        @app.route("/api/sessions/kick-all", methods=["POST"])
        async def kick_all():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            return jsonify({"kicked": self.control.kick_all()})

        @app.route("/api/devices/<device_id>/kick", methods=["POST"])
        async def kick_device(device_id):
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            return jsonify({"kicked": self.control.kick_device(device_id)})

        @app.route("/api/devices/<device_id>/rename", methods=["POST"])
        async def rename(device_id):
            data = await request.get_json(silent=True)
            name = data.get("name") if isinstance(data, dict) else None
            if not isinstance(name, str) or not name.strip():
                return jsonify({"error": "name is required"}), 400
            if self.store.get(device_id) is None:
                return jsonify({"error": "no such device"}), 404
            try:
                device = self.store.rename(device_id, name)
            except ValueError as e:
                return jsonify({"error": str(e)}), 409
            return jsonify({"device": public_device(device)})

        @app.route("/api/private-apps", methods=["GET", "POST"])
        async def private_apps():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            if request.method == "GET":
                return jsonify({"private_apps": self.control.list_private_apps()})
            data = await request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"error": "invalid body"}), 400
            try:
                updated = self.control.update_private_apps(
                    data.get("action"), data.get("pattern")
                )
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            return jsonify({"private_apps": updated})

        @app.route("/api/networks", methods=["POST"])
        async def networks():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            data = await request.get_json(silent=True)
            try:
                wanted = data["networks"]
                return jsonify({"networks": self.control.set_networks(wanted)})
            except (KeyError, TypeError, ValueError) as e:
                return jsonify({"error": str(e)}), 400

        @app.route("/api/lockouts/clear", methods=["POST"])
        async def clear_lockouts():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            data = await request.get_json(silent=True)
            ip = data.get("ip") if isinstance(data, dict) else None
            return jsonify({"cleared": self.control.unlock_ip(ip)})

        @app.route("/api/settings/cursor-size", methods=["POST"])
        async def set_cursor_size_api():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            data = await request.get_json(silent=True)
            size = data.get("size") if isinstance(data, dict) else None
            try:
                applied = self.control.set_cursor_size_value(size)
            except (TypeError, ValueError) as e:
                return jsonify({"error": str(e)}), 400
            return jsonify({"cursor_size": applied})

        @app.route("/api/monitors")
        async def admin_monitors():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            loop = asyncio.get_running_loop()
            try:
                monitors = await loop.run_in_executor(None, self.control.list_monitors)
            except Exception as e:
                return jsonify({"error": str(e)}), 502
            return jsonify({"monitors": monitors})

        @app.route("/api/monitors/<name>/<op>", methods=["POST"])
        async def admin_monitor_switch(name, op):
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            loop = asyncio.get_running_loop()
            try:
                res = await loop.run_in_executor(
                    None, self.control.switch_monitor, name, op
                )
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            except Exception as e:
                return jsonify({"error": str(e)}), 409
            return jsonify(res)

        @app.route("/api/scripts")
        async def admin_scripts():
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            return jsonify({"scripts": self.control.list_scripts()})

        @app.route("/api/scripts/<filename>/run", methods=["POST"])
        async def admin_run_script(filename):
            if self.control is None:
                return jsonify({"error": "control bridge unavailable"}), 503
            try:
                ran = self.control.run_script(filename)
            except FileNotFoundError as e:
                return jsonify({"error": str(e)}), 404
            except Exception as e:
                return jsonify({"error": str(e)}), 500
            return jsonify({"executed": ran})

        return app


async def run(site, stop):
    """Serves the admin page until `stop` (an asyncio.Event) is set."""
    from hypercorn.asyncio import serve
    from hypercorn.config import Config

    if answers(site.port):
        print(f"admin page: 127.0.0.1:{site.port} is taken, the page is off")
        return
    config = Config()
    config.bind = [f"127.0.0.1:{site.port}"]
    site.write_info()
    print(
        f"admin page on http://127.0.0.1:{site.port} (open it with: python jfremote.py admin)"
    )
    try:
        await serve(site.app, config, shutdown_trigger=stop.wait)
    except Exception as e:
        print(f"admin page: could not listen on 127.0.0.1:{site.port}: {e}")
    finally:
        site.remove_info()


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf" content="__CSRF__">
<title>jfremote admin</title>
<style nonce="__NONCE__">
:root { --bg:#1d2021; --panel:#282828; --line:#3c3836; --fg:#ebdbb2; --dim:#a89984;
  --aqua:#458588; --red:#cc241d; --green:#98971a; color-scheme: dark; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.45 system-ui, sans-serif; }
main { max-width: 1020px; margin: 0 auto; padding: 20px 16px 48px; }
h1 { font-size: 22px; margin: 0 0 4px; }
h1 small { color: var(--dim); font-weight: 400; }
h2 { font-size: 15px; letter-spacing: .04em; text-transform: uppercase; color: var(--dim); margin: 28px 0 10px; }
section { background: var(--panel); border: 1px solid var(--line); border-radius: 12px; padding: 14px 16px; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid var(--line); vertical-align: middle; }
th { color: var(--dim); font-weight: 500; font-size: 13px; }
tr:last-child td { border-bottom: 0; }
.dim { color: var(--dim); }
.live { color: var(--green); }
.error { color: var(--red); }
button, select, input { font: inherit; color: var(--fg); background: var(--bg); border: 1px solid var(--line);
  border-radius: 8px; padding: 6px 10px; }
button { cursor: pointer; }
button:hover { border-color: var(--aqua); }
button.primary { background: var(--aqua); border-color: var(--aqua); }
button.danger:hover { border-color: var(--red); color: var(--red); }
.row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.out-list { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.out-chip { display: inline-flex; align-items: center; gap: 4px; font-size: 13px; }
.hidden { display: none; }
#paircode { font-size: 28px; font-weight: 700; letter-spacing: 3px; margin: 0; }
#qr { width: 220px; height: 220px; border-radius: 8px; background: #ebdbb2; }
#pairbox { margin-top: 14px, gap: 18px, }
code { display: block; word-break: break-all; font-size: 12px; color: var(--dim); max-width: 460px; }
pre { margin: 0; max-height: 280px; overflow: auto; font-size: 12px; white-space: pre-wrap; word-break: break-all; }
.scroll { overflow-x: auto; }
</style>
</head>
<body>
<main>
  <h1>jfremote <small>admin</small></h1>
  <div class="dim">Only this PC can open this page. Phones never see it. Phones see no outputs and have no menu by default until allowed below.</div>

  <h2>Devices</h2>
  <section class="scroll">
    <table>
      <thead><tr><th>Name</th><th>Access</th><th>Menu</th><th>Allowed outputs</th><th>Last seen</th><th>Last address</th><th>Paired</th><th></th></tr></thead>
      <tbody id="rows"></tbody>
    </table>
    <div id="empty" class="dim hidden">No paired devices yet. Add one below.</div>
    <div id="deverr" class="error"></div>
  </section>

  <h2>Add a device</h2>
  <section>
    <div class="row">
      <select id="level">
        <option value="control">Control (everything)</option>
        <option value="view">View only (windows)</option>
      </select>
      <input id="host" placeholder="This PC's address (optional)" size="28" autocomplete="off">
      <button id="show" class="primary">Show QR code</button>
    </div>
    <div id="pairerr" class="error"></div>
    <div id="pairbox" class="row hidden">
      <img id="qr" alt="Pairing QR code">
      <div>
        <div id="pairstate"></div>
        <div id="pairinfo" class="dim"></div>
        <p class="dim">Or paste this link in the app (Settings):</p>
        <code id="pairlink"></code>
        <div id="browserpair" class="hidden">
          <p>In a browser on another computer, open <code id="pairopen"></code> and type</p>
          <p id="paircode"></p>
        </div>
        <p><button id="cancel">Cancel pairing</button></p>
      </div>
    </div>
  </section>

  <h2>Activity</h2>
  <section><pre id="log" class="dim"></pre></section>
</main>
<script nonce="__NONCE__">
"use strict";
const csrf = document.querySelector("meta[name=csrf]").content;
const $ = (id) => document.getElementById(id);

async function api(path, method, body) {
  const response = await fetch(path, {
    method: method || "GET",
    credentials: "same-origin",
    headers: { "X-Admin-Csrf": csrf, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try { data = await response.json(); } catch (e) { /* no body */ }
  if (!response.ok) throw new Error((data && data.error) || "HTTP " + response.status);
  return data;
}

function ago(seconds) {
  if (seconds < 5) return "now";
  if (seconds < 90) return Math.round(seconds) + " s ago";
  if (seconds < 5400) return Math.round(seconds / 60) + " min ago";
  if (seconds < 172800) return Math.round(seconds / 3600) + " h ago";
  return Math.round(seconds / 86400) + " days ago";
}

function cell(row, text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  row.appendChild(td);
  return td;
}

async function saveOutputs(deviceId, outputs) {
  try {
    await api("/api/devices/" + encodeURIComponent(deviceId) + "/outputs", "POST", { outputs });
  } catch (e) {
    $("deverr").textContent = e.message;
  }
  loadDevices();
  loadLog();
}

async function loadDevices() {
  let data, outData;
  try {
    [data, outData] = await Promise.all([
      api("/api/devices"),
      api("/api/outputs").catch(() => ({ outputs: [] })),
    ]);
  } catch (e) {
    $("deverr").textContent = e.message;
    return;
  }
  $("deverr").textContent = "";
  const rows = $("rows");
  if (rows.contains(document.activeElement)) return; // do not pull a menu/input away while active
  rows.replaceChildren();
  $("empty").classList.toggle("hidden", data.devices.length > 0);
  const availableOutputs = (outData && Array.isArray(outData.outputs)) ? outData.outputs : [];

  for (const device of data.devices) {
    const row = document.createElement("tr");
    cell(row, device.name);

    const access = document.createElement("td");
    const select = document.createElement("select");
    for (const level of ["control", "view"]) {
      const option = document.createElement("option");
      option.value = level;
      option.textContent = level;
      select.appendChild(option);
    }
    select.value = device.permissions;
    select.addEventListener("change", async () => {
      try {
        await api("/api/devices/" + encodeURIComponent(device.id) + "/access", "POST", { level: select.value });
      } catch (e) {
        $("deverr").textContent = e.message;
      }
      select.blur();
      loadDevices();
      loadLog();
    });
    access.appendChild(select);
    row.appendChild(access);

    const menuCell = document.createElement("td");
    const menuBox = document.createElement("input");
    menuBox.type = "checkbox";
    menuBox.checked = device.menu === true;
    menuBox.title = "Applications, Steam, commands and monitors in the phone's menu";
    menuBox.addEventListener("change", async () => {
      try {
        await api("/api/devices/" + encodeURIComponent(device.id) + "/menu", "POST", { allowed: menuBox.checked });
      } catch (e) {
        $("deverr").textContent = e.message;
      }
      menuBox.blur();
      loadDevices();
      loadLog();
    });
    menuCell.appendChild(menuBox);
    row.appendChild(menuCell);

    const outCell = document.createElement("td");
    const outWrap = document.createElement("div");
    outWrap.className = "out-list";
    const allowed = Array.isArray(device.allowed_outputs) ? [...device.allowed_outputs] : [];
    const candidates = [];
    for (const o of availableOutputs) {
      if (o && o.name && !candidates.includes(o.name)) candidates.push(o.name);
    }
    for (const saved of allowed) {
      if (!candidates.includes(saved)) candidates.push(saved);
    }
    for (const outName of candidates) {
      const lbl = document.createElement("label");
      lbl.className = "out-chip";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = allowed.includes(outName);
      cb.addEventListener("change", () => {
        const next = cb.checked
          ? Array.from(new Set([...allowed, outName]))
          : allowed.filter((x) => x !== outName);
        saveOutputs(device.id, next);
      });
      lbl.appendChild(cb);
      lbl.appendChild(document.createTextNode(outName));
      outWrap.appendChild(lbl);
    }
    if (candidates.length === 0) {
      const none = document.createElement("span");
      none.className = "dim";
      none.textContent = "none";
      outWrap.appendChild(none);
    }
    const addInput = document.createElement("input");
    addInput.placeholder = "e.g. TRANSIENT*";
    addInput.size = 12;
    addInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        const val = addInput.value.trim();
        if (val) {
          addInput.blur();
          saveOutputs(device.id, Array.from(new Set([...allowed, val])));
        }
      }
    });
    outWrap.appendChild(addInput);
    outCell.appendChild(outWrap);
    row.appendChild(outCell);

    const age = data.now - device.last_seen;
    cell(row, ago(age), age < 30 ? "live" : "dim");
    cell(row, device.last_ip || "-", "dim");
    cell(row, new Date(device.created * 1000).toLocaleDateString(), "dim");

    const actions = document.createElement("td");
    const revoke = document.createElement("button");
    revoke.className = "danger";
    revoke.textContent = "Revoke";
    revoke.addEventListener("click", async () => {
      if (!confirm("Revoke " + device.name + "? It has to be paired again.")) return;
      try {
        await api("/api/devices/" + encodeURIComponent(device.id) + "/revoke", "POST");
      } catch (e) {
        $("deverr").textContent = e.message;
      }
      loadDevices();
      loadLog();
    });
    actions.appendChild(revoke);
    row.appendChild(actions);
    rows.appendChild(row);
  }
}

async function loadLog() {
  try {
    const data = await api("/api/log");
    const log = $("log");
    const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 8;
    log.textContent = data.lines.join("\\n") || "Nothing logged yet.";
    if (atEnd) log.scrollTop = log.scrollHeight;
  } catch (e) {
    $("log").textContent = e.message;
  }
}

let pairTimer = null;
let pairExpires = 0;

function stopPairing() {
  if (pairTimer) clearInterval(pairTimer);
  pairTimer = null;
}

function finishPairing(message, className) {
  stopPairing();
  const state = $("pairstate");
  state.textContent = message;
  state.className = className || "";
  $("qr").classList.add("hidden");
  $("pairlink").textContent = "";
  $("browserpair").classList.add("hidden");
  $("cancel").classList.add("hidden");
  loadDevices();
  loadLog();
}

async function pollPairing() {
  let data;
  try {
    data = await api("/api/pair");
  } catch (e) {
    return;
  }
  if (data.state === "open") {
    const left = Math.max(0, Math.round(pairExpires - Date.now() / 1000));
    $("pairstate").textContent = "Waiting for the phone... " + Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0");
    return;
  }
  if (data.state === "paired") finishPairing("Paired: " + data.device.name + " (" + data.device.permissions + ")", "live");
  else if (data.state === "expired") finishPairing("The code expired. Show a new one.", "error");
  else finishPairing("The pairing was closed (too many wrong codes, or another pairing replaced it).", "error");
}

$("show").addEventListener("click", async () => {
  $("pairerr").textContent = "";
  stopPairing();
  try {
    const data = await api("/api/pair", "POST", {
      view_only: $("level").value === "view",
      host: $("host").value.trim() || null,
    });
    pairExpires = data.expires;
    const qr = $("qr");
    if (data.qr) { qr.src = data.qr; qr.classList.remove("hidden"); }
    else {
      qr.classList.add("hidden");
      $("pairerr").textContent = "No QR image: install segno for the Python that runs jfremote (pip install segno). The link below still works.";
    }
    $("pairlink").textContent = data.uri;
    const info = ["Address " + data.host + ":" + data.port + ", " + data.permissions + " access"];
    if (data.bluetooth) info.push("Bluetooth adapter " + data.bluetooth + ": pair the phone with this PC in the Bluetooth settings first");
    if (data.bluetooth_missing) info.push("Bluetooth is on in the ini, but no adapter was found");
    if (data.others.length) info.push("This PC is also at " + data.others.join(", ") + " (type one above to use it)");
    $("paircode").textContent = data.code;
    $("pairopen").textContent = "https://" + data.host + ":" + data.port;
    $("browserpair").classList.remove("hidden");
    $("pairinfo").textContent = info.join(". ");
    $("pairstate").className = "";
    $("cancel").classList.remove("hidden");
    $("pairbox").classList.remove("hidden");
    pollPairing();
    pairTimer = setInterval(pollPairing, 1000);
    loadLog();
  } catch (e) {
    $("pairerr").textContent = e.message;
  }
});

$("cancel").addEventListener("click", async () => {
  stopPairing();
  try { await api("/api/pair/cancel", "POST"); } catch (e) { /* closed already */ }
  $("pairbox").classList.add("hidden");
  loadLog();
});

loadDevices();
loadLog();
setInterval(loadDevices, 3000);
setInterval(loadLog, 5000);
</script>
</body>
</html>
"""
