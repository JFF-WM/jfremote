import sys

if __name__ == "__main__" and len(sys.argv) > 1:
    # `python jfremote.py pair|devices|revoke|access|outputs|admin|rotate-cert|service|restart`: no jff, uinput or GTK needed for these
    from jfremote_security import cli_main

    sys.exit(cli_main(sys.argv[1:]))

if __name__ == "__main__":
    # a second one would get in the way of the first before it finds the port taken
    from jfremote_security import DEFAULT_PORT
    from jfremote_service import answers

    if answers(DEFAULT_PORT):
        sys.exit(f"jfremote already runs (port {DEFAULT_PORT} is taken)")

import asyncio
import base64
import json
import math
import os
import re
import shlex
import shutil
import socket
import struct
import subprocess
import threading
import time
import tomllib
import uuid
import vdf
import requests
from concurrent.futures import ThreadPoolExecutor
import netifaces
import tldextract
from quart import (
    Quart,
    abort,
    copy_current_websocket_context,
    g,
    jsonify,
    Response,
    request,
    send_file,
    websocket,
)
import functools
import gi
from pathlib import Path

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gtk, Gio, Gdk, GdkPixbuf

import jfremote_admin
import jfremote_audio as window_audio
import opus_sound
import jfremote_bluetooth as bluetooth
import jfremote_notifications as phone_notifications
import game_library
import game_play
import notes_sync
import jfremote_security as security
import jff_theme
import phone_screen
import player_seat
import virtual_touch
import web_screen
import uploads
import x11_primary
from jff_ipc import Jff, JffError, WindowStreamConn, CastConn, connect_unix
from stream_rate import SAMPLE_S, PhoneSocket, RateControl
from video_link import Endpoint, VideoLink
from pad_seats import STAY_S as PADS_STAY_S
from pad_seats import PadSeats
from virtual_input import MAX_PADS, VirtualInput

jff = Jff()
keys = VirtualInput()

app = Quart(__name__)
# the only request body read before a phone is paired is /pair's: keep every body small
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024


class PhoneRequest(app.request_class):
    """Only a piece of a file from the phone may be bigger."""

    def __init__(self, method, scheme, path, *args, **kwargs):
        if path.startswith("/api/upload/"):
            kwargs["max_content_length"] = uploads.CHUNK
        super().__init__(method, scheme, path, *args, **kwargs)


app.request_class = PhoneRequest
file_uploads = uploads.Uploads()


@app.before_serving
async def follow_jff_clicks():
    jff.follow_clicks()


bluetooth_service = None


@app.before_serving
async def start_bluetooth():
    global bluetooth_service
    if BLUETOOTH:
        bluetooth_service = bluetooth.BluetoothService(BIND_ADDRESS, jfremote_port)
        bluetooth_service.start()


@app.before_serving
async def remember_output_scales():
    # before any phone is connected: what the monitors are drawn at now is what they go back to
    await asyncio.get_running_loop().run_in_executor(None, scales.start)


@app.before_serving
async def recover_hidden_layers():
    # panels an earlier run left hidden (it was killed) come back before any phone connects
    await asyncio.get_running_loop().run_in_executor(None, layers.start)


@app.before_serving
async def recover_phone_screens():
    # a window an earlier run left on a phone's screen comes back
    await asyncio.get_running_loop().run_in_executor(None, phone_screens.start)
    await asyncio.get_running_loop().run_in_executor(None, game_plays.start)


@app.before_serving
async def start_admin_page():
    global admin_stop, admin_task
    if not ADMIN_PORT:
        return
    site = jfremote_admin.AdminSite(
        devices, INI, jfremote_port, ADMIN_PORT, control=server_control
    )
    admin_stop = asyncio.Event()
    admin_task = asyncio.ensure_future(jfremote_admin.run(site, admin_stop))


@app.after_serving
async def stop_admin_page():
    if admin_stop is None:
        return
    admin_stop.set()
    try:
        await asyncio.wait_for(admin_task, 3)
    except Exception as e:
        print(f"admin page: did not stop cleanly: {e}")


@app.after_serving
async def save_device_state():
    devices.flush()
    clear_active_clients()
    # leave the monitors as they were found, whatever the phones asked for
    scales.shutdown()
    layers.shutdown()
    phone_screens.shutdown()
    game_plays.shutdown()


local_network_range = ""
jfremote_port = 5000

# Define the upload directory
UPLOAD_DIR = os.path.expanduser("~/Downloads")

BASE_DIR = Path(__file__).parent
CONFIG_DIR = Path(os.path.expanduser("~/.config/jfremote"))
MENU_FILE = CONFIG_DIR / "menu.json"

config_paths = [str(CONFIG_DIR / "config.ini")]

local_network_range = ""  # Default value: the network of this PC

for file_path in config_paths:
    try:
        with open(file_path, "rb") as f:
            config = tomllib.load(f)
            local_network_range = config.get("local_network_range", "")
            break  # Stop after the first successful read
    except FileNotFoundError:
        print(f"Info: The file '{file_path}' was not found.")
    except tomllib.TOMLDecodeError:
        print(f"Error: The file '{file_path}' is not a valid TOML file.")
    except Exception as e:
        print(f"An unexpected error occurred while reading '{file_path}': {e}")


# --- security: the certificate, the paired phones, what is never captured -------------------------
# (the phones are paired with `python jfremote.py pair`, see jfremote_security.py)

INI = security.load_ini(config_paths)
if INI.get("api_token"):
    print(
        "Info: api_token in config.ini is not used any more: pair the phone with `python jfremote.py pair`"
    )
# the phone's notifications are shown on this desktop (jfconnect forwards them), unless the ini says no
PHONE_NOTIFICATIONS = INI.get("phone_notifications", True) is not False
phone_notification_limits = phone_notifications.RateLimiter()
# jfshell's notes are synced with the phones, unless the ini says no
PHONE_NOTES = INI.get("phone_notes", True) is not False
notes_store = notes_sync.NotesStore()
# windows of these apps (app ids, * and ? allowed) are never captured: the app shows a placeholder
PRIVATE_APPS = security.parse_private_apps(INI.get("private_apps"))
# what the admin page added or removed (the ini is left alone): kept across restarts
PRIVATE_APPS_FILE = security.state_dir() / "private_apps.json"


def load_private_apps_overrides():
    """Applies private_apps.json (patterns added or removed from the admin page) on top of the ini's list."""
    try:
        data = json.loads(PRIVATE_APPS_FILE.read_text(encoding="utf-8"))
        added = security.parse_private_apps(data.get("added"))
        removed = security.parse_private_apps(data.get("removed"))
    except (OSError, ValueError, AttributeError):
        return [], []
    for pattern in added:
        if pattern not in PRIVATE_APPS:
            PRIVATE_APPS.append(pattern)
    PRIVATE_APPS[:] = [p for p in PRIVATE_APPS if p not in removed]
    return added, removed


_PRIVATE_ADDED, _PRIVATE_REMOVED = load_private_apps_overrides()


def save_private_apps_overrides(action, pattern):
    """Remembers one add or remove of the admin page. Best effort: the change is live either way."""
    added, removed = _PRIVATE_ADDED, _PRIVATE_REMOVED
    if action == "add":
        if pattern not in added:
            added.append(pattern)
        if pattern in removed:
            removed.remove(pattern)
    else:
        if pattern in added:
            added.remove(pattern)
        if pattern not in removed:
            removed.append(pattern)
    try:
        security._write_private(
            PRIVATE_APPS_FILE,
            json.dumps({"added": added, "removed": removed}, indent=2).encode(),
        )
    except OSError as e:
        print(f"private apps: not saved: {e}")


# the address the server listens on: an IP or an interface name (empty: every interface)
BIND_ADDRESS = security.resolve_bind(INI.get("bind_address"))
CERT_FILE, KEY_FILE, CERT_FINGERPRINT = security.ensure_certificate()
# phones may also reach the server over a Bluetooth link (`bluetooth = true` in the ini)
BLUETOOTH = INI.get("bluetooth") is True
devices = security.DeviceStore()
attempts = security.AttemptLimiter()
stream_slots = security.StreamSlots()
# the admin page listens on 127.0.0.1 only: `admin_port` in the ini, the server's port + 1 by default, 0 turns it off
ADMIN_PORT = jfremote_port + 1
try:
    ADMIN_PORT = int(INI.get("admin_port", ADMIN_PORT))
except (TypeError, ValueError):
    print(
        "Info: admin_port in config.ini is not a number, the admin page uses the default"
    )
if not 0 <= ADMIN_PORT <= 65535 or ADMIN_PORT == jfremote_port:
    print(f"Info: admin_port {ADMIN_PORT} cannot be used, the admin page is off")
    ADMIN_PORT = 0
admin_stop = None
admin_task = None


# --- lag diagnosis ---------------------------------------------------------------------------------
# Prints "[lag] ..." lines only while something is slow (JFREMOTE_LAG=0 turns it off, JFREMOTE_LAG=all
# prints a line every second while moves arrive). Each field is the worst value of the last second:
#   loop      event loop was blocked this long (a sync call or the GIL held by a thread)
#   gap       phone went quiet in the middle of continuous motion: network/phone stall, or loop blocked
#   burst     messages that arrived in the 100 ms after such a stall (a backlog draining at once)
#   pool      a pointer move waited this long for a free thread of the default executor
#   lock      ...waited this long for the jff pointer-stream lock (another call was holding it)
#   send      ...the write to jff took this long (jff not reading its socket: its buffer is full)
#   jff_rtt   jff took this long to answer `cursor-position` after the moves before it (jff itself is slow)
#   merged    most moves folded into one write (the worker was stuck for that many moves)
#   queue     jobs waiting for a thread in the default executor
LAG_MODE = os.environ.get("JFREMOTE_LAG", "1")
LAG_LIMITS = {
    "loop": 40,
    "gap": 150,
    "pool": 30,
    "lock": 20,
    "send": 20,
    "jff_rtt": 50,
    "merged": 8,
    "queue": 3,
}


def lag_print(text):
    now = time.time()
    stamp = (
        time.strftime("%H:%M:%S", time.localtime(now))
        + f".{int(now * 1000) % 1000:03d}"
    )
    print(f"{stamp} [lag] {text}", flush=True)


class LagWatch:
    def __init__(self):
        self.on = LAG_MODE != "0"
        self.all = LAG_MODE == "all"
        self._lock = threading.Lock()
        self._max = {}
        self._moves = 0
        self._window = time.monotonic()
        self._last_arrival = 0.0
        self._streak = 0
        self._burst_until = 0.0
        self._burst_n = 0
        self._started = False
        self.windows_streams = (
            0  # open /ws/windows sockets (thumbnails compete for the same threads)
        )

    def note(self, name, value):
        if not self.on:
            return
        with self._lock:
            if value > self._max.get(name, 0.0):
                self._max[name] = value

    def jff_timing(self, kind, lock_wait, call):
        if kind == "move":
            self.note("lock", lock_wait)
            self.note("send", call)

    def moved(self, merged):
        self.note("merged", merged)

    def arrival(self, is_move):
        """Called for every message that comes in on /ws."""
        if not self.on:
            return
        now = time.monotonic()
        if self._burst_until:
            if now < self._burst_until:
                self._burst_n += 1
            else:
                lag_print(
                    f"burst after stall: {self._burst_n} messages in 100 ms (normal is ~10)"
                )
                self.note("burst", self._burst_n)
                self._burst_until = 0.0
        if not is_move:
            return
        with self._lock:
            self._moves += 1
        gap = (now - self._last_arrival) * 1000 if self._last_arrival else 0
        self._last_arrival = now
        if gap and gap < 40:
            self._streak += 1
            return
        if gap > LAG_LIMITS["gap"] and self._streak >= 5:
            self.note("gap", gap)
            lag_print(
                f"stall: no move for {gap:.0f} ms in the middle of continuous motion ({self._streak} moves before)"
            )
            self._burst_until = now + 0.1
            self._burst_n = 0
        self._streak = 0

    def start(self):
        if self.on and not self._started:
            self._started = True
            jff.on_timing = self.jff_timing
            asyncio.ensure_future(self._monitor())

    async def _monitor(self):
        loop = asyncio.get_running_loop()
        last = time.monotonic()
        probed = last
        while True:
            await asyncio.sleep(0.02)
            now = time.monotonic()
            self.note("loop", (now - last - 0.02) * 1000)
            last = now
            if now - self._window < 1.0:
                continue
            with self._lock:
                worst, moves = self._max, self._moves
                self._max, self._moves = {}, 0
            self._window = now
            if moves:
                # how far behind jff itself is: its answer comes after every move sent before it
                started = time.monotonic()
                try:
                    await asyncio.wait_for(loop.run_in_executor(None, jff.barrier), 5)
                    worst["jff_rtt"] = max(
                        worst.get("jff_rtt", 0.0), (time.monotonic() - started) * 1000
                    )
                except Exception as e:
                    lag_print(f"jff did not answer cursor-position in 5 s: {e!r}")
            queue = getattr(
                getattr(loop, "_default_executor", None), "_work_queue", None
            )
            if queue is not None:
                worst["queue"] = queue.qsize()
            slow = [k for k, v in worst.items() if v > LAG_LIMITS.get(k, 1e9)]
            if slow or (self.all and moves):
                fields = " ".join(f"{k}={worst[k]:.0f}" for k in sorted(worst))
                flag = " SLOW:" + ",".join(slow) if slow else ""
                lag_print(
                    f"moves/s={moves} windows_streams={self.windows_streams} {fields}{flag}"
                )


lagwatch = LagWatch()


@app.before_serving
async def start_lag_watch():
    lagwatch.start()


def _timed(fn, *args):
    """`fn(*args)` for the executor, noting how long it waited for a free thread."""
    submitted = time.monotonic()

    def run():
        lagwatch.note("pool", (time.monotonic() - submitted) * 1000)
        return fn(*args)

    return run


class PointerMover:
    """Pointer moves, off the event loop, over jff's long-lived `pointer-stream`.

    The touchpad and the air mouse send ~80 moves a second. A move only adds to what is waiting;
    one worker sends it to jff (a single small write, jff does not answer), and everything that
    arrived while the worker was busy goes out as one move: relative moves (`move_cursor_rel`)
    are added up, so no motion is lost, absolute ones (`move_cursor`, kept for older phones)
    keep only the newest target.
    """

    MAX_STEP = (
        1_000_000  # a delta jff can read as a whole number, whatever the phone sent
    )

    def __init__(self):
        self._target = None
        self._rel = [0, 0]
        self._merged = 0  # moves received since the worker last took what was waiting
        self._running = False
        # JFREMOTE_STATS=1 prints, once a second while moves arrive, how many came in and how many reached jff
        self._stats = os.environ.get("JFREMOTE_STATS") == "1"
        self._window = time.monotonic()
        self._received = self._to_jff = 0
        self.last_move = time.monotonic()

    def _count(self):
        now = time.monotonic()
        if now - self._window >= 1:
            print(f"moves/s: received={self._received} to_jff={self._to_jff}")
            self._window = now
            self._received = self._to_jff = 0

    def _received_one(self):
        self.last_move = time.monotonic()
        if self._stats:
            self._received += 1
            self._count()
        if not self._running:
            self._running = True
            asyncio.ensure_future(self._run())

    def move(self, x, y):
        """Absolute: the newest target wins."""
        self._target = (int(round(x)), int(round(y)))
        self._merged += 1
        self._received_one()

    def move_rel(self, dx, dy):
        """Relative: added to what is waiting."""
        step = self.MAX_STEP
        self._rel[0] = max(-step, min(step, self._rel[0] + int(round(dx))))
        self._rel[1] = max(-step, min(step, self._rel[1] + int(round(dy))))
        self._merged += 1
        self._received_one()

    async def idle(self):
        """Wait until every move received so far was sent to jff (a position answer must include them)."""
        while self._running:
            await asyncio.sleep(0.002)

    async def settle(self):
        """`idle`, and then until jff has handled them: for what goes to jff on another connection."""
        await self.idle()
        await asyncio.get_running_loop().run_in_executor(None, jff.barrier)

    async def _run(self):
        loop = asyncio.get_running_loop()
        try:
            while self._target is not None or self._rel != [0, 0]:
                target, self._target = self._target, None
                dx, dy = self._rel
                self._rel = [0, 0]
                lagwatch.moved(self._merged)
                self._merged = 0
                self._to_jff += 1
                try:
                    if target is not None:
                        await loop.run_in_executor(
                            None, _timed(jff.move_cursor, *target)
                        )
                    if dx or dy:
                        await loop.run_in_executor(
                            None, _timed(jff.move_cursor_rel, dx, dy)
                        )
                except Exception as e:
                    print(f"Failed to move cursor: {e}")
        finally:
            self._running = False


mover = PointerMover()


class WheelScroller:
    """Mouse wheel notches, off the websocket loop.

    A scroll only adds to what is waiting (up is negative); one worker sends the net total to jff
    as a single `scroll`, so a burst of messages is one call and the loop never waits for jff.
    """

    def __init__(self):
        self._pending = 0
        self._running = False

    def add(self, direction, notches):
        self._pending += notches if direction == "down" else -notches
        if not self._running:
            self._running = True
            asyncio.ensure_future(self._run())

    async def _run(self):
        loop = asyncio.get_running_loop()
        try:
            while self._pending:
                await (
                    mover.settle()
                )  # the pointer is where the finger was before the wheel turns
                total, self._pending = self._pending, 0
                direction = "down" if total > 0 else "up"
                left = abs(total)
                while left:
                    chunk = min(left, 100)  # jff takes at most 100 notches per scroll
                    left -= chunk
                    try:
                        await loop.run_in_executor(None, jff.scroll, direction, chunk)
                    except Exception as e:
                        print(f"Failed to scroll: {e}")
        finally:
            self._running = False


scroller = WheelScroller()


WINDOW_RECT_SECONDS = (
    0.5  # how long a window's position is trusted (it can be moved meanwhile)
)
window_rects = {}  # (device_id, window_id) -> (when, (x, y, width, height))


def window_allowed_for_device(view, device):
    """True only when `device` is allowed to see the output `view` lives on."""
    if device is None:
        return True
    if phone_screens.owns(device["id"], view.get("id")):
        return True  # it came from an allowed one
    if game_plays.owns(device["id"], view.get("id")):
        return True  # the phone started it
    live_device = devices.get(device["id"]) or device
    return security.output_allowed(live_device, view.get("output"))


def _read_window_rect(view_id, device=None):
    """Where a window is in the shared space (blocking: run in a thread), None when gone or disallowed."""
    view = next((v for v in jff.windows() if v["id"] == view_id), None)
    if view is None or not window_allowed_for_device(view, device):
        return None
    try:
        return (
            float(view["x"]),
            float(view["y"]),
            float(view["width"]),
            float(view["height"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


async def window_rect(view_id, device=None):
    """(x, y, width, height) of a window, looked up again when the last answer is old."""
    now = time.monotonic()
    key = (device["id"] if device else None, view_id)
    cached = window_rects.get(key)
    if cached is not None and now - cached[0] < WINDOW_RECT_SECONDS:
        return cached[1]
    rect = await asyncio.get_running_loop().run_in_executor(
        None, _read_window_rect, view_id, device
    )
    if rect is None:
        window_rects.pop(key, None)
    else:
        window_rects[key] = (now, rect)
    return rect


# the buttons jff clicks itself, the others go through uinput
JFF_CLICKS = {"BTN_LEFT": "left", "BTN_RIGHT": "right", "BTN_MIDDLE": "middle"}


def get_temporary_cursor_size():
    config_path = str(CONFIG_DIR / "config.ini")

    try:
        with open(config_path, "rb") as f:
            config = tomllib.load(f)
        return config.get("temporary_cursor_size", 64)  # Default to 64 if not found
    except FileNotFoundError:
        print(f"Config file not found at {config_path}")
        return 64
    except tomllib.TOMLDecodeError:
        print("Invalid TOML format in config file")
        return 64


def get_cursor_size():
    try:
        result = subprocess.run(
            "gsettings get org.gnome.desktop.interface cursor-size".split(),
            capture_output=True,
            text=True,
            check=True,
        )
        return int(result.stdout.strip())
    except (ValueError, subprocess.SubprocessError) as e:
        print(f"Error getting cursor size: {e}")
        return 32  # Fallback to default size


DEFAULT_CURSOR_SIZE = get_cursor_size()
TEMPORARY_CURSOR_SIZE = get_temporary_cursor_size()
RESET_DELAY_SECONDS = 10

# Global timer object (None initially)
reset_timer = None


def launch_steam_game_hidden(app_id):
    try:
        # This is the most reliable method to launch without showing Steam UI
        subprocess.Popen(
            [
                "steam",
                "-silent",  # Prevents Steam UI from showing
                "-applaunch",  # Direct game launch parameter
                app_id,
                "-novid",  # Skip game splash screens (if supported by game)
            ]
        )
        return True
    except Exception as e:
        print(f"Error launching game: {e}")
        return False


def get_steam_installed_games():
    steam_path = ""
    # Common Steam installation locations
    possible_paths = [
        os.path.expanduser("~/.local/share/Steam"),  # Linux
        os.path.expanduser("~/.steam/steam"),  # Alternative Linux
        "C:/Program Files (x86)/Steam",  # Windows
        "C:/Program Files/Steam",  # Alternative Windows
    ]

    # Find Steam installation path
    for path in possible_paths:
        if os.path.exists(path):
            steam_path = path
            break

    if not steam_path:
        return {}

    # Improved exclusion patterns
    exclude_patterns = [
        r"^Proton.*",  # All Proton versions
        r"^Steam Linux Runtime.*",
        r"^Steamworks Common Redist.*",
        r"^Steam Client.*",
        r"^Steam Controller.*",
        r"^SteamVR.*",
        r"^Vulkan.*",
        r"^Pressure Vessel.*",
        r"^Mesa.*",
        r"^DXVK.*",
        r"^BattleEye.*",
        r"^EasyAntiCheat.*",
    ]

    # Parse libraryfolders.vdf
    libraryfolders_path = os.path.join(steam_path, "steamapps", "libraryfolders.vdf")
    if not os.path.exists(libraryfolders_path):
        return {}

    with open(libraryfolders_path, "r", encoding="utf-8") as f:
        library_data = vdf.load(f)

    games_dict = {}
    appids = []

    # Check each library folder
    for folder_id, folder_data in library_data.get("libraryfolders", {}).items():
        if not folder_id.isdigit():
            continue

        apps_path = os.path.join(folder_data["path"], "steamapps")

        # Check for appmanifest files
        for filename in os.listdir(apps_path):
            if filename.startswith("appmanifest_") and filename.endswith(".acf"):
                app_id = filename[12:-4]
                appmanifest_path = os.path.join(apps_path, filename)

                with open(appmanifest_path, "r", encoding="utf-8") as f:
                    app_data = vdf.load(f)["AppState"]

                game_name = app_data.get("name", "Unknown")

                # Skip if no name or matches exclusion patterns
                if not game_name or game_name == "Unknown":
                    continue

                # Check against all exclusion patterns
                if any(
                    re.match(pattern, game_name, re.IGNORECASE)
                    for pattern in exclude_patterns
                ):
                    continue

                # Add to dictionary and collect appid for API call
                games_dict[game_name] = {
                    "appid": app_id,
                    "image_url": None,  # Will be filled by API call
                }
                appids.append(app_id)

    # Fetch image URLs from Steam API in batches
    def fetch_game_image(appid):
        try:
            url = f"https://store.steampowered.com/api/appdetails?appids={appid}"
            response = requests.get(url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                if data.get(appid, {}).get("success", False):
                    game_data = data[appid]["data"]
                    # Try multiple image fields in order of preference
                    for image_field in [
                        "header_image",
                        "capsule_image",
                        "capsule_imagev5",
                        "background",
                    ]:
                        if image_field in game_data and game_data[image_field]:
                            return {"appid": appid, "image_url": game_data[image_field]}
        except Exception as e:
            print(f"Error fetching data for appid {appid}: {e}")
        return None

    # Use threading to speed up API calls
    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(fetch_game_image, appids))

    # Update games_dict with image URLs
    for result in results:
        if result:
            for game_name, game_data in games_dict.items():
                if game_data["appid"] == result["appid"]:
                    games_dict[game_name]["image_url"] = result["image_url"]
                    break
    return {
        game_name: {"appid": data["appid"], "image_url": data["image_url"]}
        for game_name, data in games_dict.items()
    }


def set_cursor_size(size):
    """Set cursor size using gsettings."""
    subprocess.run(
        ["gsettings", "set", "org.gnome.desktop.interface", "cursor-size", str(size)]
    )


# Only the gsettings fallback needs this: jff's `cursor-size` ignores a size that is in use already.
cursor_enlarged = False


def reset_cursor_size():
    """Back to the normal cursor size: jff's `cursor-size reset`, gsettings for a jff without it."""
    global cursor_enlarged
    cursor_enlarged = False
    try:
        jff.reset_cursor_size()
    except JffError:
        set_cursor_size(DEFAULT_CURSOR_SIZE)


def schedule_cursor_reset():
    """Cancel any pending reset and schedule a new one."""
    global reset_timer

    # Cancel previous timer (if active)
    if reset_timer:
        reset_timer.cancel()

    # Schedule new reset
    reset_timer = threading.Timer(RESET_DELAY_SECONDS, reset_cursor_size)
    reset_timer.start()


def enlarge_cursor():
    """Make the cursor big for a while (until it rests for RESET_DELAY_SECONDS).

    jff draws the cursor, so `cursor-size set` is asked first. A jff without that command
    (older than the patch) gets the old gsettings way, which only runs when the cursor is not
    big already because it is slow.
    """
    global cursor_enlarged
    try:
        jff.set_cursor_size(TEMPORARY_CURSOR_SIZE)
    except JffError:
        if not cursor_enlarged:
            cursor_enlarged = True
            set_cursor_size(TEMPORARY_CURSOR_SIZE)
    schedule_cursor_reset()


def set_temporary_cursor_size(size):
    """The size the cursor gets from now on while the pointer moves (the phone's setting), 1 to 512."""
    global TEMPORARY_CURSOR_SIZE, cursor_enlarged
    size = int(size)
    if not 1 <= size <= 512:
        raise ValueError("the cursor size must be 1 to 512")
    TEMPORARY_CURSOR_SIZE = size
    # the gsettings fallback only sets the size when the cursor is not big already
    cursor_enlarged = False


ENLARGE_EVERY = 1.0  # seconds between two enlargings while the pointer keeps moving
_last_enlarge = 0.0


def enlarge_cursor_soon():
    """Make the cursor big because the pointer is moving, at most once a second.

    Called for every relative move, so it must cost nothing most of the time: the work goes to
    a thread and a move in the last second does nothing. Moving the pointer is what enlarges
    the cursor now, the phone does not have to ask for the pointer position for that.
    """
    global _last_enlarge
    now = time.monotonic()
    if now - _last_enlarge < ENLARGE_EVERY:
        return
    _last_enlarge = now

    def run():
        try:
            enlarge_cursor()
        except Exception as e:
            print(f"Failed to enlarge the cursor: {e}")

    asyncio.get_running_loop().run_in_executor(None, run)


def get_local_ip():
    try:
        # Get all network interfaces
        interfaces = netifaces.interfaces()
        for interface in interfaces:
            # Skip common VPN interface names (adjust as needed)
            if "tun" in interface or "tap" in interface or "vpn" in interface.lower():
                continue  # Skip VPN interfaces

            # Get addresses for the interface
            addresses = netifaces.ifaddresses(interface)
            if netifaces.AF_INET in addresses:
                for link in addresses[netifaces.AF_INET]:
                    ip = link["addr"]
                    if not ip.startswith("127."):  # Skip loopback addresses
                        return ip
        return None
    except Exception as e:
        print(f"Error retrieving local IP: {e}")
        return None


def get_local_network_range():
    local_ip = get_local_ip()
    if not local_ip:
        return None

    netmask = "255.255.255.0"  # Assuming a common local netmask
    ip_bin = struct.unpack(">I", socket.inet_aton(local_ip))[0]
    netmask_bin = struct.unpack(">I", socket.inet_aton(netmask))[0]
    network_bin = ip_bin & netmask_bin
    network_address = socket.inet_ntoa(struct.pack(">I", network_bin))
    cidr_prefix = bin(netmask_bin).count("1")
    return f"{network_address}/{cidr_prefix}"


# the panel can change them while jfremote runs (/api/networks of the admin page)
ALLOWED_IP_RANGES = security.allowed_networks(INI)
if not ALLOWED_IP_RANGES and not local_network_range and not security.networks_path().exists():
    ALLOWED_IP_RANGES = security.parse_networks(get_local_network_range())
if not ALLOWED_IP_RANGES:
    print(
        "Warning: no network is allowed, so no phone is let in"
        + (" except over Bluetooth" if BLUETOOTH else "")
        + ": set local_network_range in config.ini"
    )

# who was turned away because of its network, and when: the last ones, for the panel
REFUSED_KEPT = 10
refused_ips = {}


def ip_in_allowed_range(ip):
    # a phone on the Bluetooth link: its connections come from this PC's own loopback range
    # (jfremote_bluetooth.source_ip), which the network never delivers
    if BLUETOOTH and bluetooth.in_bluetooth_range(ip):
        return True
    if security.in_networks(ip, ALLOWED_IP_RANGES):
        return True
    refused_ips.pop(ip, None)
    refused_ips[ip] = time.time()
    if len(refused_ips) > REFUSED_KEPT:
        refused_ips.pop(next(iter(refused_ips)))
    return False


def get_domain_name(url):
    extracted = tldextract.extract(url)
    return f"{extracted.domain}"


def edge_command(url):
    """The shell line that opens url as an Edge app window; the url is quoted, so it stays one word."""
    prefix = "mullvad-exclude " if shutil.which("mullvad-exclude") else ""
    return (
        "XDG_SESSION_TYPE=wayland MOZ_ENABLE_WAYLAND=1 GDK_BACKEND=wayland "
        f"{prefix}microsoft-edge-stable --enable-features=UseOzonePlatform "
        f"--ozone-platform=wayland --gtk-version=4 {shlex.quote('--app=' + url)}"
    )


def focus_if_already_open(streaming):
    streaming = get_domain_name(streaming)
    if streaming == "paramountplus":
        streaming = "paramount"
    print(streaming)
    for view in jff.views():
        title = (view["title"] or "").lower()
        if len(title.split()) <= 1:
            continue
        app_id = view["app_id"] or ""
        if "microsoft-edge" in app_id.lower() and streaming in title:
            jff.focus(view["id"])
            jff.fullscreen(view["id"])
            return True
    return False


# --- clipboard: text both ways, through wl-clipboard (jff keeps its history of what is copied) ---

CLIPBOARD_MAX_BYTES = 1024 * 1024


def clipboard_read():
    """The text on the PC's clipboard ("" when it is empty or not text). Blocking: run in a thread."""
    try:
        result = subprocess.run(
            ["wl-paste", "--no-newline", "--type", "text"],
            capture_output=True,
            timeout=3,
        )
    except FileNotFoundError:
        raise RuntimeError("wl-clipboard is not installed (wl-paste)") from None
    if result.returncode != 0:
        return ""  # wl-paste fails when nothing, or nothing textual, is copied
    return result.stdout[:CLIPBOARD_MAX_BYTES].decode("utf-8", errors="replace")


def clipboard_write(text):
    """Puts text on the PC's clipboard. Blocking: run in a thread."""
    try:
        subprocess.run(
            ["wl-copy"],
            input=text.encode(),
            stdout=subprocess.DEVNULL,  # wl-copy stays behind to serve the text: do not wait for its pipes
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=True,
        )
    except FileNotFoundError:
        raise RuntimeError("wl-clipboard is not installed (wl-copy)") from None


TYPE_TEXT_MAX_CHARS = 2000
TERMINAL_APPS = (
    "foot",
    "kitty",
    "alacritty",
    "wezterm",
    "konsole",
    "xterm",
    "terminal",
    "ghostty",
)


def type_text(text):
    """Types text that has characters with no key on a US layout (accents, emoji, dictation).

    Puts it on the clipboard, pastes it, then puts back the text that was there (an empty or
    non-text clipboard is left alone). Terminals paste with Ctrl+Shift+V. Blocking: run in a thread.
    """
    previous = ""
    try:
        previous = clipboard_read()
    except Exception:
        pass
    clipboard_write(text)
    time.sleep(0.08)
    terminal = False
    try:
        focused = jff.focused() or {}
        app_id = (focused.get("app_id") or "").lower()
        terminal = any(name in app_id for name in TERMINAL_APPS)
    except Exception:
        pass
    keys.press_key("C-S-KEY_V" if terminal else "C-KEY_V")
    time.sleep(0.25)  # the target app reads the clipboard after the key arrives
    if previous:
        clipboard_write(previous)


def upload_directory(folder=None):
    """The folder a received file goes to, created when missing.

    The phone's own choice wins (Settings > folder on the PC), then `upload_dir` of the ini, then
    ~/Downloads. A relative path is inside the home folder. Only folders inside `upload_roots` of the
    ini (default: the folder files go to without a choice of the phone) are accepted, so a paired
    phone cannot write anywhere else. The scripts folder is never accepted: a file put there can run.
    """
    default = str(INI.get("upload_dir") or "").strip() or UPLOAD_DIR
    wanted = (folder or "").strip() or default
    wanted = os.path.expanduser(wanted)
    if not os.path.isabs(wanted):
        wanted = os.path.join(os.path.expanduser("~"), wanted)
    path = os.path.realpath(
        wanted
    )  # also resolves symlinks, so none can lead out of the roots
    scripts = os.path.realpath(SCRIPTS_DIR)
    if path == scripts or path.startswith(scripts + os.sep):
        raise ValueError("files cannot be sent to the scripts folder")
    roots = INI.get("upload_roots", [default])
    if isinstance(roots, str):
        roots = [roots]
    roots = [
        os.path.realpath(os.path.expanduser(str(r))) for r in roots if str(r).strip()
    ]
    if not any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots):
        raise ValueError(
            f"{path} is outside the folders this PC accepts files in ({', '.join(roots)})"
        )
    os.makedirs(path, exist_ok=True)
    return path


def save_upload(folder, filename, file_bytes):
    """Writes a received file without replacing one that exists (a second shot.png becomes shot (1).png).

    Returns (name it was saved as, folder). Blocking: run in a thread.
    """
    directory = upload_directory(folder)
    stem, ext = os.path.splitext(filename)
    candidate, n = filename, 0
    while True:
        try:
            with open(os.path.join(directory, candidate), "xb") as file:
                file.write(file_bytes)
            return candidate, directory
        except FileExistsError:
            n += 1
            candidate = f"{stem} ({n}){ext}"


class VolumeControl:
    def __init__(self):
        self.volume_step = 25  # Volume change step in percentage
        self.max_volume = 200  # Maximum volume level
        self.min_volume = 0  # Minimum volume level

    def _get_current_volume(self):
        """Get the current volume percentage."""
        result = subprocess.run(
            ["pactl", "get-sink-volume", "@DEFAULT_SINK@"],
            capture_output=True,
            text=True,
        )
        # Extract the volume percentage from the output
        volume_line = result.stdout.splitlines()[0]
        volume_percent = int(volume_line.split("/")[1].strip().replace("%", ""))
        return volume_percent

    def _set_volume(self, volume):
        """Set the volume to a specific percentage."""
        subprocess.run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{volume}%"])

    def volup(self):
        """Increase the volume by the volume step."""
        current_volume = self._get_current_volume()
        new_volume = min(self.max_volume, current_volume + self.volume_step)
        self._set_volume(new_volume)
        print(f"Volume increased to {new_volume}%")

    def voldown(self):
        """Decrease the volume by the volume step."""
        current_volume = self._get_current_volume()
        new_volume = max(self.min_volume, current_volume - self.volume_step)
        self._set_volume(new_volume)
        print(f"Volume decreased to {new_volume}%")


SCRIPTS_DIR = os.path.join(os.path.dirname(__file__), "scripts")


def get_icon_path(icon_name, size=64):
    """Get the full path of an icon from its name in GTK4."""
    try:
        display = Gdk.Display.get_default()
        theme = Gtk.IconTheme.get_for_display(display)

        # Handle both string names and Gio.ThemedIcon objects
        if isinstance(icon_name, Gio.ThemedIcon):
            icon = icon_name
        else:
            icon = Gio.ThemedIcon.new(icon_name)

        paintable = theme.lookup_by_gicon(
            icon=icon,
            size=size,
            scale=1,
            direction=Gtk.TextDirection.LTR,
            flags=Gtk.IconLookupFlags.FORCE_REGULAR,
        )

        if paintable:
            icon_file = paintable.get_file()
            if icon_file:
                return icon_file.get_path()

        # Fallback to manual search
        for theme_dir in theme.get_search_path():
            for ext in ["png", "svg"]:
                paths_to_try = [
                    f"{icon_name}.{ext}",
                    f"{size}x{size}/apps/{icon_name}.{ext}",
                    f"scalable/apps/{icon_name}.{ext}",
                ]
                for rel_path in paths_to_try:
                    full_path = os.path.join(theme_dir, rel_path)
                    if os.path.exists(full_path):
                        return full_path

        return None

    except Exception as e:
        print(f"Error in get_icon_path: {e}")
        return None


def load_icon_to_pixbuf(file_path):
    try:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file(file_path)
        return pixbuf
    except Exception as e:
        print(f"Error loading icon: {e}")
        return None


def pixbuf_to_response(pixbuf):
    try:
        success, buffer = pixbuf.save_to_bufferv("png", [], [])
        if success:
            return Response(buffer, content_type="image/png")
    except Exception as e:
        print(f"Error converting pixbuf to response: {e}")
    return None


@app.route("/app_icon/<icon_name>")
async def app_icon(icon_name):
    try:
        # Handle ThemedIcon objects
        if icon_name.startswith("GThemedIcon") or icon_name.startswith("ThemedIcon"):
            icon_names = []
            if "icon-names=" in icon_name:
                start = icon_name.find("icon-names=") + len("icon-names=")
                end = icon_name.find("]", start)
                icon_names = [
                    n.strip().strip("'\"") for n in icon_name[start:end].split(",")
                ]

            for name in icon_names:
                path = get_icon_path(name)
                if path:
                    pixbuf = load_icon_to_pixbuf(path)
                    if pixbuf:
                        response = pixbuf_to_response(pixbuf)
                        if response:
                            return response

            icon_name = icon_names[0] if icon_names else "application-x-executable"

        # Regular icon lookup
        path = get_icon_path(icon_name)
        if path:
            pixbuf = load_icon_to_pixbuf(path)
            if pixbuf:
                response = pixbuf_to_response(pixbuf)
                if response:
                    return response

        # Fallback SVG (same as before)
        fallback_svg = f"""
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
            <rect width="100" height="100" fill="#333130"/>
            <rect x="10" y="10" width="80" height="80" rx="15" fill="#458588"/>
            <text x="50" y="65" font-family="Arial" font-size="50" 
                  fill="#ebdbb2" text-anchor="middle">{icon_name[0].upper() if icon_name else "?"}</text>
        </svg>
        """
        return Response(fallback_svg, content_type="image/svg+xml")

    except Exception as e:
        print(f"Error in app_icon endpoint: {e}")
        return Response(status=404)


DESKTOP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-]{0,200}$")


@app.route("/api/phone_notification", methods=["POST"])
async def phone_notification():
    """A notification of the phone (jfconnect's notification service), shown on the desktop."""
    if not PHONE_NOTIFICATIONS:
        return (
            jsonify(
                {
                    "error": "notifications from the phone are off on this PC (phone_notifications = false)"
                }
            ),
            403,
        )
    note = phone_notifications.parse(await request.get_json(silent=True))
    if note is None:
        return jsonify({"error": "a notification needs a title or a text"}), 400
    now = time.monotonic()
    if not phone_notification_limits.allow(g.device["id"], now):
        wait = phone_notification_limits.wait(g.device["id"], now)
        return (
            jsonify({"error": "too many notifications, try again later"}),
            429,
            {"Retry-After": str(wait)},
        )
    if not phone_notifications.show(note):
        return jsonify({"error": "notify-send is not installed on the PC"}), 501
    return jsonify({"status": "ok"})


async def upload_step(step, *args):
    """Runs one step of a file from the phone in a thread: (what it gave, None) or (None, the error to answer)."""
    try:
        return await asyncio.get_running_loop().run_in_executor(None, step, *args), None
    except (uploads.UploadError, ValueError, OSError) as e:
        return None, (jsonify({"error": getattr(e, "strerror", None) or str(e)}), 409)


@app.route("/api/upload", methods=["POST"])
async def upload_begin():
    """A file is coming: `{"name", "size", "folder"}`, the last two may be missing."""
    body = await request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    # only the plain file name counts: no folder, no ".." can take it out of the upload folder
    name = security.safe_filename(body.get("name"))
    size, folder = body.get("size"), body.get("folder") or ""
    if name is None:
        return jsonify({"error": "invalid file name"}), 400
    if not isinstance(folder, str) or not (size is None or type(size) is int and size >= 0):
        return jsonify({"error": "invalid folder or size"}), 400
    device = g.device["id"]
    key, error = await upload_step(
        lambda: file_uploads.begin(device, upload_directory(folder), name, size)
    )
    return error or jsonify({"id": key, "chunk": uploads.CHUNK})


@app.route("/api/upload/<key>", methods=["POST"])
async def upload_piece(key):
    """A piece of the file as the body, `?at=` is where it starts."""
    at = request.args.get("at", type=int)
    if at is None or at < 0:
        return jsonify({"error": "at is missing"}), 400
    data = await request.get_data()
    received, error = await upload_step(file_uploads.write, key, g.device["id"], at, data)
    return error or jsonify({"received": received})


@app.route("/api/upload/<key>/finish", methods=["POST"])
async def upload_finish(key):
    body = await request.get_json(silent=True)
    size = body.get("size") if isinstance(body, dict) else None
    saved, error = await upload_step(file_uploads.finish, key, g.device["id"], size)
    return error or jsonify({"name": saved[0], "folder": saved[1]})


@app.route("/api/upload/<key>/cancel", methods=["POST"])
async def upload_cancel(key):
    _, error = await upload_step(file_uploads.cancel, key, g.device["id"])
    return error or jsonify({"status": "ok"})


SPEED_SECONDS_MAX = 10


@app.route("/api/speed")
async def speed_test():
    """Data for `?seconds=`, as fast as it goes: jftv measures the network with it."""
    seconds = max(1, min(request.args.get("seconds", 5, type=int), SPEED_SECONDS_MAX))

    async def data():
        part = os.urandom(64 * 1024)
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            yield part

    headers = {"Content-Type": "application/octet-stream", "Cache-Control": "no-store"}
    return data(), 200, headers


@app.route("/api/notes/sync", methods=["POST"])
async def notes_sync_route():
    """The phone's changes to jfshell's notes in, everything new since its last time out."""
    if not PHONE_NOTES:
        return jsonify({"error": "notes are off on this PC (phone_notes = false)"}), 403
    body = await request.get_json(silent=True)
    try:
        if not isinstance(body, dict):
            raise ValueError("a sync is an object")
        since = body.get("since", 0)
        raw = body.get("changes", [])
        if isinstance(since, bool) or not isinstance(since, int):
            raise ValueError("since is not a number")
        if not isinstance(raw, list) or len(raw) > notes_sync.MAX_CHANGES:
            raise ValueError("too many changes at once")
        changes = [notes_sync.parse_change(change) for change in raw]
    except (ValueError, notes_sync.NotesError) as e:
        return jsonify({"error": str(e)}), 400
    try:
        found = await asyncio.get_running_loop().run_in_executor(
            None, notes_store.sync, since, changes
        )
    except notes_sync.NotesError as e:
        return jsonify({"error": str(e)}), 503
    return jsonify(found)


@app.route("/api/notes/images/<name>")
async def notes_image(name):
    """An image of a note. Its name never means another picture, so the phone may keep it."""
    path = notes_store.image(name) if PHONE_NOTES else None
    if path is None:
        return jsonify({"error": "no such image"}), 404
    response = await send_file(path)
    response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return response


@app.route("/launch_app", methods=["POST"])
async def launch_app():
    try:
        data = await request.get_json()
        command = data.get("command")

        if not command:
            return jsonify({"error": "No command provided"}), 400

        # Remove .desktop extension if present
        if command.endswith(".desktop"):
            command = command[:-8]  # Remove '.desktop' suffix

        # a desktop file id, never something gtk-launch would read as an option
        if not isinstance(command, str) or not DESKTOP_ID.match(command):
            return jsonify({"error": "Invalid application id"}), 400

        try:
            # First try gtk-launch
            subprocess.Popen(["gtk-launch", command])
            return jsonify({"status": "success", "method": "gtk-launch"})
        except Exception as e:
            print(f"gtk-launch failed: {e}")
            # Fallback to default application launch
            app_info = Gio.DesktopAppInfo.new(command + ".desktop")
            if app_info:
                app_info.launch()
                return jsonify({"status": "success", "method": "desktop-app-info"})
            return jsonify({"error": "Failed to launch application"}), 500

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# Add this before_request handler


@app.before_request
async def check_auth():
    # every route needs the token of a paired phone (and the permission for the route), except
    # the icon the menu loads from /static and /pair, which only works while `pair` has a pairing open
    # a phone outside local_network_range is refused here too (the websockets check it themselves)
    if server_control.paused and not request.path.startswith("/static/"):
        return jsonify({"error": "jfremote is paused on the PC"}), 503
    if not ip_in_allowed_range(request.remote_addr):
        return jsonify({"error": "this address is not allowed"}), 403
    if request.method == "POST" and request.path == "/pair":
        return
    device, failure = security.check_request(
        devices,
        attempts,
        request.headers,
        request.remote_addr,
        request.method,
        request.path,
    )
    if failure:
        status, message, wait = failure
        return (
            jsonify({"error": message}),
            status,
            ({"Retry-After": str(wait)} if wait else {}),
        )
    g.device = device


@app.before_websocket
async def check_ws_auth():
    # before_request does not run for websockets: without this /ws was open to the whole subnet
    if server_control.paused:
        abort(503)
    device, failure = security.check_request(
        devices,
        attempts,
        websocket.headers,
        websocket.remote_addr,
        "GET",
        websocket.path,
    )
    if failure:
        abort(failure[0])
    g.device = device


@app.route("/pair", methods=["POST"])
async def pair():
    """A phone trades the one-time code from the QR for its own token (see jfremote_security.handle_pair)."""
    if not ip_in_allowed_range(request.remote_addr):
        return jsonify({"error": "not allowed from this network"}), 403
    payload = await request.get_json(silent=True)
    browser = isinstance(payload, dict) and payload.get("browser") is True
    if browser and not security.same_origin(request.headers):
        return jsonify({"error": "asked by another page"}), 403
    status, body = security.handle_pair(
        devices, attempts, request.remote_addr, payload
    )
    if not browser:
        return jsonify(body), status
    token = body.pop("token", None)  # not for the page's scripts
    response = jsonify(body)
    response.status_code = status
    if token:
        response.set_cookie(
            security.COOKIE,
            token,
            max_age=security.COOKIE_SECONDS,
            path="/",
            secure=True,
            httponly=True,
            samesite="Strict",
        )
    return response


@app.route("/")
async def web_page():
    """The page for browsers (see web_screen)."""
    response = await send_file(Path(app.root_path) / "static/web/index.html")
    response.headers.update(web_screen.HEADERS)
    return response


@app.route("/web/session")
async def web_session():
    """Whether this browser is paired. Not a failed attempt when it is not: every visit asks."""
    token = security.cookie_token(request.headers)
    device = devices.find_by_token(token) if token else None
    if device is None:
        return jsonify({"paired": False})
    return jsonify(
        {
            "paired": True,
            "name": device["name"],
            "control": security.allows(device["permissions"], security.CONTROL),
            "menu": security.menu_allowed(device),
        }
    )


@app.route("/scripts")
def list_scripts():
    scripts = []
    for filename in os.listdir(SCRIPTS_DIR):
        if filename.endswith(".py"):
            script_path = os.path.join(SCRIPTS_DIR, filename)
            with open(script_path, "r") as file:
                content = file.read()
                # Extract the label from the template
                label_match = re.search(r"LABEL:\s*(.*)", content)
                label = (
                    label_match.group(1).strip()
                    if label_match
                    else filename.replace(".py", "")
                )
                scripts.append({"filename": filename, "label": label})
    return scripts


# Route to serve the commands.html page


# Route to display Steam games


@app.route("/api/menu")
async def api_menu():
    """The cards of menu.json (name, icon, url, position) for the app's menu screen."""
    try:
        cards = json.loads(MENU_FILE.read_text())
    except (OSError, ValueError) as e:
        print(f"menu.json could not be read: {e}")
        return jsonify([])
    cards = [c for c in cards if c.get("name") and c.get("icon") and c.get("url")]
    cards.sort(
        key=lambda c: c["position"]
        if isinstance(c.get("position"), int)
        else float("inf")
    )
    return jsonify(cards)


@app.route("/api/apps")
async def api_apps():
    """Installed desktop apps as JSON: name, desktop file (command) and icon name."""
    found = []
    for app_info in Gio.AppInfo.get_all():
        if not app_info.should_show():
            continue
        icon = app_info.get_icon()
        names = icon.get_names() if hasattr(icon, "get_names") else None
        found.append(
            {
                "name": app_info.get_name(),
                "command": app_info.get_id(),
                "icon": (names or ["application-default-icon"])[0],
            }
        )
    found.sort(key=lambda a: a["name"].lower())
    return jsonify(found)


@app.route("/api/steam")
async def api_steam():
    """Installed Steam games as JSON: name, appid, image_url (may be null)."""
    loop = asyncio.get_running_loop()
    games = await loop.run_in_executor(None, get_steam_installed_games)
    return jsonify(
        [
            {"name": name, "appid": game["appid"], "image_url": game["image_url"]}
            for name, game in sorted((games or {}).items())
        ]
    )


installed_games = game_library.GameLibrary(apps=Gio.AppInfo.get_all)


@app.route("/api/games")
async def api_games():
    """Every installed game as JSON: id, name, store, cover (a path here, an https URL or null), icon
    (a path here or null, of an application), last_played (seconds since 1970, 0 for not known), minutes
    played, and running (it has a window now)."""

    def read():
        games = installed_games.games()
        try:
            running = game_plays.running_games(games)
        except JffError:
            running = ()
        return [{**game.to_json(), "running": game.id in running} for game in games]

    return jsonify(await asyncio.get_running_loop().run_in_executor(None, read))


@app.route("/api/games/<number>/close", methods=["POST"])
async def api_game_close(number):
    """Close a game, `{"force": true}` and the reply as for `/api/windows/<id>/close`."""
    device, force = g.device, await force_wanted()

    def close():
        game = installed_games.get(number)
        if game is None:
            raise JffError("this game is not installed any more")
        return game_plays.close(device["id"], game, force)

    try:
        closed = await asyncio.get_running_loop().run_in_executor(None, close)
    except JffError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"closed": closed})


@app.route("/api/games/<number>/cover")
async def api_game_cover(number):
    loop = asyncio.get_running_loop()
    cover = await loop.run_in_executor(None, installed_games.cover, number)
    if cover is None:
        return jsonify({"error": "no cover"}), 404
    data, kind = cover
    headers = {"Content-Type": kind, "Cache-Control": "private, max-age=86400"}
    return data, 200, headers


# --- monitors: switch one off while you watch something on another -------------------------

MONITOR_NAME = re.compile(r"^[A-Za-z0-9_.:+@-]{1,64}$")
DRM_SYSFS = Path("/sys/class/drm")
# monitors this server switched off, by plain name (DP-1), with the name jff knew them by
switched_off = {}


def plain_monitor_name(name):
    """card1-DP-1 -> DP-1: the DRM connector name without the card."""
    return re.sub(r"^card\d+-", "", name)


def list_monitors():
    """The monitors jff lights, then the connected ones that are off (blocking: run in a thread)."""
    monitors = []
    for output in jff.outputs():
        name = output.get("name") or output.get("output")
        if not name or str(name).startswith("TRANSIENT"):
            continue  # virtual monitors cannot be switched
        monitors.append(
            {
                "name": name,
                "width": output.get("width"),
                "height": output.get("height"),
                "enabled": True,
            }
        )
    lit = {plain_monitor_name(m["name"]) for m in monitors}
    # a monitor that is off is not in jff's list any more: ask the kernel what is plugged in
    off = set(switched_off)
    try:
        for status in DRM_SYSFS.glob("card*-*/status"):
            if status.read_text().strip() == "connected":
                off.add(plain_monitor_name(status.parent.name))
    except OSError:
        pass
    for plain in sorted(off - lit):
        monitors.append(
            {
                "name": switched_off.get(plain, plain),
                "width": None,
                "height": None,
                "enabled": False,
            }
        )
    return monitors


@app.route("/api/monitors")
async def api_monitors():
    """Every monitor with whether jff lights it, for the app's Monitors screen."""
    try:
        return jsonify(
            await asyncio.get_running_loop().run_in_executor(None, list_monitors)
        )
    except JffError as e:
        return jsonify({"error": str(e)}), 502


@app.route("/api/monitors/<name>/<op>", methods=["POST"])
async def api_monitor_switch(name, op):
    """Switch a monitor on, off or toggle it (jff's `output on|off|toggle`)."""
    if op not in ("on", "off", "toggle") or not MONITOR_NAME.match(name):
        return jsonify({"error": "bad monitor or operation"}), 400
    try:
        reply = await asyncio.get_running_loop().run_in_executor(
            None, jff.output_enable, op, name
        )
    except JffError as e:
        return jsonify({"error": str(e)}), 409
    enabled = bool(reply.get("enabled"))
    if enabled:
        switched_off.pop(plain_monitor_name(name), None)
    else:
        switched_off[plain_monitor_name(name)] = name
    return jsonify({"name": name, "enabled": enabled})


# --- output scale: the phone can ask for bigger monitors while it is connected ---------------------

# what a phone may ask for (jff itself takes 0.25 to 10)
OUTPUT_SCALE_MIN, OUTPUT_SCALE_MAX = 0.5, 4.0


def _output_scale_restore_delay():
    """`output_scale_restore_delay` (seconds) from the ini: how long a gone phone is waited for."""
    value = INI.get("output_scale_restore_delay", 3)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 3.0
    return max(0.0, min(float(value), 600.0))


def parse_output_scale(args):
    """The scale in a `set_output_scale` message's args, or ValueError with a sentence for the phone."""
    try:
        scale = float(args[0])
    except (IndexError, TypeError, ValueError):
        raise ValueError("a scale like 1.5 is needed") from None
    if not OUTPUT_SCALE_MIN <= scale <= OUTPUT_SCALE_MAX:  # also false for nan
        raise ValueError(
            f"the scale must be {OUTPUT_SCALE_MIN:g} to {OUTPUT_SCALE_MAX:g}"
        )
    return scale


class OutputScales:
    """Draws the monitors at the scale a connected phone asks for, and puts them back after.

    The defaults are read when the server starts (`start`), before a phone can connect. They are
    read again when the first phone asks, because the user may have changed a scale since, and
    that is what the monitors must go back to. Scales are set through jff's `output-scale`, which
    does not light a monitor again: nothing moves to another monitor and the screen stays on.

    A phone holds the scale from its request until its websocket closes. The monitors go back
    `restore_delay` seconds after the last phone is gone, so a wifi blip does not make them
    jump twice. Two phones: the last request wins, and when it leaves the other one's is applied.

    What is changed is kept in a file until it is put back, so a server that was killed puts
    the monitors back the next time it starts.
    """

    def __init__(self, jff, state_file, restore_delay):
        self._jff = jff
        self._file = state_file
        self._delay = restore_delay
        self._lock = threading.RLock()
        self._defaults = {}  # monitor -> the scale it goes back to
        self._changed = (
            set()
        )  # the monitors set to a phone's scale and not put back yet
        self._holders = {}  # session -> the scale it asked for, the last asked is the last item
        self._timer = None

    def _lit(self):
        """Monitor -> scale of every monitor jff lights, virtual ones left out. Blocking."""
        scales = {}
        for output in self._jff.outputs():
            name = output.get("name") or output.get("output")
            if name and not str(name).startswith("TRANSIENT"):
                scales[name] = self._jff.output_scale(name)
        return scales

    def start(self):
        """Put back what an earlier run left changed, then store the defaults. Blocking."""
        with self._lock:
            self._recover()
            try:
                self._defaults = self._lit()
            except JffError as e:
                # jff is not up yet, or has no `output-scale`: the first request finds out
                print(f"output scale: defaults not read: {e}")
            else:
                print(f"output scale: defaults {self._defaults}")

    def request(self, session, scale):
        """A phone wants every lit monitor at `scale` until it goes. Returns the scale. Blocking.

        JffError when no monitor could be changed (no `output-scale` in jff, say).
        """
        with self._lock:
            self._cancel_timer()
            live = self._lit()
            if self._changed:
                # still at a phone's scale: only a monitor plugged in since is new
                for name, current in live.items():
                    self._defaults.setdefault(name, current)
            else:
                self._defaults.update(live)
            self._save_state(live)
            applied, failure = None, None
            for name in live:
                try:
                    applied = self._jff.set_output_scale(name, scale)
                    self._changed.add(name)
                except JffError as e:
                    failure = e
            if applied is None:
                raise failure or JffError("no monitor is lit")
            self._holders.pop(session, None)
            self._holders[session] = scale
            return applied

    def release(self, session):
        """A phone is gone. Quick and never talks to jff: the work is done after the delay."""
        with self._lock:
            if self._holders.pop(session, None) is None:
                return
            self._cancel_timer()
            self._timer = threading.Timer(self._delay, self._settle)
            self._timer.daemon = True
            self._timer.start()

    def shutdown(self):
        """The server stops: the monitors go back at once, whoever is still connected."""
        with self._lock:
            self._cancel_timer()
            self._holders.clear()
            self._restore()

    def _cancel_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _settle(self):
        with self._lock:
            self._timer = None
            if self._holders:
                scale = next(reversed(self._holders.values()))
                for name in sorted(self._changed):
                    try:
                        self._jff.set_output_scale(name, scale)
                    except JffError as e:
                        print(f"output scale: {name}: {e}")
            else:
                self._restore()

    def _restore(self):
        if not self._changed:
            return
        for name in sorted(self._changed):
            try:
                scale = self._jff.set_output_scale(name, self._defaults[name])
                print(f"output scale: {name} back to {scale:g}")
            except JffError as e:
                # unplugged, or jff restarted and has its config's scale: nothing left to put back
                print(f"output scale: {name} not put back: {e}")
        self._changed.clear()
        try:
            self._file.unlink()
        except OSError:
            pass

    def _save_state(self, names):
        data = {"defaults": {name: self._defaults[name] for name in names}}
        try:
            tmp = self._file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            os.chmod(tmp, 0o600)
            tmp.replace(self._file)
        except OSError as e:
            print(f"output scale: could not write {self._file}: {e}")

    def _recover(self):
        try:
            defaults = json.loads(self._file.read_text()).get("defaults", {})
        except (OSError, ValueError, AttributeError):
            return
        for name, scale in defaults.items():
            try:
                self._jff.set_output_scale(name, scale)
                print(
                    f"output scale: {name} back to {scale:g} (left over from the last run)"
                )
            except (JffError, TypeError) as e:
                print(f"output scale: {name} not put back: {e}")
        try:
            self._file.unlink()
        except OSError:
            pass


scales = OutputScales(
    jff, security.state_dir() / "output_scales.json", _output_scale_restore_delay()
)


phone_screens = phone_screen.PhoneScreens(
    jff, security.state_dir() / "phone_screens.json"
)

game_plays = game_play.GamePlays(
    jff,
    security.state_dir() / "game_plays.json",
    speakers=opus_sound.Speakers(),
    main=x11_primary.primaries,
)


# --- panels: the phone can ask for them to be hidden while it is connected --------------------------


class LayerHider:
    """Hides the PC's panels (jff's `layer-all hide`) while a phone that asked is connected.

    jff gives the room the panels held to the windows while they are hidden. A phone holds them
    hidden from its request until its websocket closes. They come back (`layer-all unhide`)
    `restore_delay` seconds after the last phone is gone, so a wifi blip does not make them
    jump twice, the same wait the monitors' scale has.

    A marker file stays while the panels are hidden, so a server that was killed brings them
    back the next time it starts.
    """

    def __init__(self, jff, state_file, restore_delay):
        self._jff = jff
        self._file = state_file
        self._delay = restore_delay
        self._lock = threading.RLock()
        self._holders = set()  # the sessions that asked
        self._hidden = False
        self._timer = None

    def start(self):
        """Bring back what an earlier run left hidden. Blocking."""
        with self._lock:
            if not self._file.exists():
                return
            try:
                self._jff.layer_all("unhide")
                print("layers: back (left hidden by the last run)")
            except JffError as e:
                # jff is not up: the marker stays for the next start
                print(f"layers: not brought back: {e}")
                return
            self._forget()

    def request(self, session):
        """A phone wants the panels hidden until it goes. Returns how many were hidden now. Blocking.

        Asked again (the phone came back) it also takes the panels that mapped since.
        JffError when jff refuses (no `layer-all` in jff, the session is locked).
        """
        with self._lock:
            self._cancel_timer()
            reply = self._jff.layer_all("hide")
            if not self._hidden:
                self._hidden = True
                try:
                    self._file.write_text("hidden\n")
                except OSError as e:
                    print(f"layers: could not write {self._file}: {e}")
            self._holders.add(session)
            return reply.get("changed", 0)

    def release(self, session):
        """A phone is gone. Quick and never talks to jff: the work is done after the delay."""
        with self._lock:
            if session not in self._holders:
                return
            self._holders.discard(session)
            self._cancel_timer()
            self._timer = threading.Timer(self._delay, self._settle)
            self._timer.daemon = True
            self._timer.start()

    def shutdown(self):
        """The server stops: the panels come back at once, whoever is still connected."""
        with self._lock:
            self._cancel_timer()
            self._holders.clear()
            self._show()

    def _cancel_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _settle(self):
        with self._lock:
            self._timer = None
            if not self._holders:
                self._show()

    def _show(self):
        if not self._hidden:
            return
        try:
            reply = self._jff.layer_all("unhide")
            print(f"layers: {reply.get('changed', 0)} back")
        except JffError as e:
            # jff went away and took its hidden panels with it: nothing left to bring back
            print(f"layers: not brought back: {e}")
        self._hidden = False
        self._forget()

    def _forget(self):
        try:
            self._file.unlink()
        except OSError:
            pass


layers = LayerHider(
    jff, security.state_dir() / "layers_hidden", _output_scale_restore_delay()
)


def get_scripts_list():
    scripts = []
    if not os.path.isdir(SCRIPTS_DIR):
        return scripts
    for filename in sorted(os.listdir(SCRIPTS_DIR)):
        if filename.endswith(".py"):
            script_path = os.path.join(SCRIPTS_DIR, filename)
            try:
                with open(script_path, "r", encoding="utf-8", errors="replace") as file:
                    content = file.read()
            except OSError:
                continue
            label_match = re.search(r"LABEL:\s*(.*)", content)
            label = (
                label_match.group(1).strip()
                if label_match
                else filename.replace(".py", "")
            )
            scripts.append({"filename": filename, "label": label})
    return scripts


def run_script_file(filename):
    path = security.script_path(SCRIPTS_DIR, filename)
    if path is None:
        raise FileNotFoundError(f"Script not found: {filename}")
    subprocess.Popen([sys.executable, path])
    return filename


def switch_monitor(name, op):
    if op not in ("on", "off", "toggle") or not MONITOR_NAME.match(name):
        raise ValueError("bad monitor or operation")
    reply = jff.output_enable(op, name)
    enabled = bool(reply.get("enabled"))
    if enabled:
        switched_off.pop(plain_monitor_name(name), None)
    else:
        switched_off[plain_monitor_name(name)] = name
    return {"name": name, "enabled": enabled}


class ServerControl:
    """In-process control bridge exposed only to the local 127.0.0.1 admin server."""

    def __init__(self):
        self.paused = False
        self._lock = threading.Lock()
        self._sessions = {}  # session_id -> dict(meta + asyncio Task)

    def register_session(self, device, kind, ip, detail=""):
        sid = uuid.uuid4().hex[:12]
        entry = {
            "id": sid,
            "device_id": device["id"],
            "device_name": device["name"],
            "kind": kind,
            "ip": ip or "",
            "detail": detail,
            "started": time.time(),
            "task": asyncio.current_task(),
        }
        with self._lock:
            self._sessions[sid] = entry
        return sid

    def unregister_session(self, sid):
        with self._lock:
            self._sessions.pop(sid, None)

    def active_sessions(self):
        with self._lock:
            items = list(self._sessions.values())
        return [
            {k: v for k, v in s.items() if k != "task"}
            for s in sorted(items, key=lambda x: x["started"])
        ]

    def kick_session(self, sid):
        with self._lock:
            entry = self._sessions.get(sid)
        if not entry:
            return False
        task = entry.get("task")
        if task and not task.done():
            task.cancel()
        security.log_event(
            f"admin kicked session={sid} kind={entry['kind']} device={entry['device_name']}"
        )
        return True

    def kick_device(self, device_id):
        with self._lock:
            sids = [
                sid
                for sid, entry in self._sessions.items()
                if entry["device_id"] == device_id
            ]
        return sum(1 for sid in sids if self.kick_session(sid))

    def kick_all(self):
        with self._lock:
            sids = list(self._sessions)
        return sum(1 for sid in sids if self.kick_session(sid))

    async def set_paused(self, paused):
        self.paused = bool(paused)
        kicked = 0
        if self.paused:
            kicked = self.kick_all()
            await self.restore_desktop()
            security.log_event("admin paused remote access")
        else:
            security.log_event("admin resumed remote access")
        return {"paused": self.paused, "kicked": kicked}

    async def restore_desktop(self):
        loop = asyncio.get_running_loop()
        if drag_modifier is not None:
            try:
                await stop_drag()
            except Exception as e:
                print(f"restore: could not stop drag: {e}")

        def _restore_sync():
            scales.shutdown()
            layers.shutdown()
            reset_cursor_size()
            for player in keys.gamepads():
                try:
                    keys.gamepad_reset(player)
                except Exception:
                    pass

        await loop.run_in_executor(None, _restore_sync)
        security.log_event("admin restored desktop state (scales/panels/cursor)")
        return {"restored": True}

    def list_private_apps(self):
        return list(PRIVATE_APPS)

    def update_private_apps(self, action, pattern):
        cleaned = str(pattern or "").strip().lower()
        if not cleaned or len(cleaned) > 120:
            raise ValueError("invalid app pattern")
        if action == "add":
            if cleaned not in PRIVATE_APPS:
                PRIVATE_APPS.append(cleaned)
                security.log_event(f"admin added private app pattern={cleaned}")
            save_private_apps_overrides("add", cleaned)
        elif action == "remove":
            if cleaned in PRIVATE_APPS:
                PRIVATE_APPS.remove(cleaned)
                security.log_event(f"admin removed private app pattern={cleaned}")
            save_private_apps_overrides("remove", cleaned)
        else:
            raise ValueError("action must be add or remove")
        return list(PRIVATE_APPS)

    def set_networks(self, wanted):
        """The networks phones may connect from. Phones that are in none of them any more are cut off."""
        networks = security.parse_networks(wanted)
        if not isinstance(wanted, list) or len(networks) != len(set(wanted)):
            raise ValueError("not a network: write it like 192.168.1.0/24")
        security.save_networks(networks)
        ALLOWED_IP_RANGES[:] = networks
        security.log_event(f"admin allowed networks={','.join(networks) or 'none'}")
        for ip in [ip for ip in refused_ips if security.in_networks(ip, networks)]:
            refused_ips.pop(ip, None)
        for session in self.active_sessions():
            if not ip_in_allowed_range(session["ip"]):
                self.kick_session(session["id"])
        return list(networks)

    def set_cursor_size_value(self, size):
        set_temporary_cursor_size(size)
        return TEMPORARY_CURSOR_SIZE

    def list_monitors(self):
        return list_monitors()

    def list_all_outputs(self):
        """All outputs known to jff (including TRANSIENT* outputs) for per-device permission setup."""
        found = []
        for output in jff.outputs():
            name = output.get("name") or output.get("output")
            if not name:
                continue
            found.append(
                {
                    "name": str(name),
                    "width": output.get("width"),
                    "height": output.get("height"),
                    "transient": str(name).startswith("TRANSIENT"),
                }
            )
        return found

    async def set_device_outputs(self, device_id, outputs):
        device = devices.set_allowed_outputs(device_id, outputs)
        allowed = list(device.get("allowed_outputs") or [])
        with ACTIVE_CLIENTS_LOCK:
            for entry in ACTIVE_CLIENTS.values():
                if entry.get("id") == device_id:
                    entry["allowed_outputs"] = list(allowed)
        for key in [k for k in window_rects if k[0] == device_id]:
            window_rects.pop(key, None)
        await push_clients_to_jfshell()
        return device

    def switch_monitor(self, name, op):
        return switch_monitor(name, op)

    def list_scripts(self):
        return get_scripts_list()

    def run_script(self, filename):
        return run_script_file(filename)

    def unlock_ip(self, ip=None):
        cleared = attempts.unlock(ip)
        security.log_event(f"admin cleared lockouts ({ip or 'all'}, removed={cleared})")
        return cleared

    def status(self):
        bt_adapter = bluetooth.adapter_address() if BLUETOOTH else ""
        return {
            "now": time.time(),
            "port": jfremote_port,
            "admin_port": ADMIN_PORT,
            "bind_address": BIND_ADDRESS,
            "host": get_local_ip() or BIND_ADDRESS,
            "fingerprint": CERT_FINGERPRINT,
            "paused": self.paused,
            "sessions": self.active_sessions(),
            "overrides": {
                "scales_active": bool(scales._changed),
                "scales_holders": len(scales._holders),
                "layers_hidden": bool(layers._hidden),
                "dragging": drag_modifier,
            },
            "bluetooth": {
                "enabled": bool(BLUETOOTH),
                "registered": bool(bluetooth_service and bluetooth_service.registered),
                "adapter": bt_adapter,
                "active_links": bluetooth_service.active_links
                if bluetooth_service
                else 0,
                "max_links": bluetooth_service.max_links if bluetooth_service else 0,
            },
            "private_apps": list(PRIVATE_APPS),
            "networks": list(ALLOWED_IP_RANGES),
            "own_networks": security.own_networks(),
            "refused": [{"ip": ip, "at": at} for ip, at in reversed(list(refused_ips.items()))],
            "cursor_size": TEMPORARY_CURSOR_SIZE,
            "locked_ips": attempts.locked_ips(),
        }


server_control = ServerControl()


# --- windows: the app's window list, with live thumbnails ------------------------------------------

# the picture sizes the app may ask for (px), and how often a window may be redrawn (per second)
THUMB_MIN, THUMB_MAX = 120, 1920
STREAM_FPS_MAX = 60
# a window whose picture did not change for a few rounds is only looked at this often (seconds)
STREAM_IDLE_INTERVAL = 0.5
# a window jff cannot draw (minimized, say) is left alone this long (seconds)
STREAM_FAILED_PAUSE = 3.0
STREAM_LIST_INTERVAL = 1.0
JPEG_QUALITY = 70
THUMB_BACKGROUND = 0x1D2021


def window_summary(view):
    """The part of a jff window the app's list needs. A private window has no title and is never captured."""
    app_id = view.get("app_id") or ""
    private = security.is_private(app_id, PRIVATE_APPS)
    return {
        "id": view["id"],
        "app_id": app_id,
        "title": "" if private else (view.get("title") or ""),
        "private": private,
        "focused": bool(view.get("focused")),
        "minimized": bool(view.get("minimized")),
        "output": view.get("output"),
        "workspace": view.get("workspace"),
    }


def list_windows(device=None):
    """Every window on an output allowed for `device` (blocking: run in a thread)."""
    return [
        window_summary(v) for v in jff.windows() if window_allowed_for_device(v, device)
    ]


def take_thumbnail(view_id, max_w, max_h):
    """The picture of a window as bytes: a JPEG (small), the PNG jff wrote when that cannot be made.

    Returns (png_digest, bytes) so a caller can tell a picture from the one before without
    converting it. Blocking: run in a thread.
    """
    # with private_apps set a picture of the whole container would show its private members
    path = jff.window_thumbnail(
        view_id, max_w, max_h, whole_container_ok=not PRIVATE_APPS
    )
    try:
        png = Path(path).read_bytes()
    finally:
        # the file is rewritten for every picture: do not leave one behind for each window ever seen
        try:
            os.unlink(path)
        except OSError:
            pass
    return hash(png), png


def thumbnail_to_jpeg(png):
    """The PNG as an opaque JPEG on the app's dark background, or None when GdkPixbuf cannot."""
    try:
        loader = GdkPixbuf.PixbufLoader.new_with_type("png")
        loader.write(png)
        loader.close()
        pixbuf = loader.get_pixbuf()
        if pixbuf.get_has_alpha():
            pixbuf = pixbuf.composite_color_simple(
                pixbuf.get_width(),
                pixbuf.get_height(),
                GdkPixbuf.InterpType.NEAREST,
                255,
                1,
                THUMB_BACKGROUND,
                THUMB_BACKGROUND,
            )
        ok, data = pixbuf.save_to_bufferv("jpeg", ["quality"], [str(JPEG_QUALITY)])
        return bytes(data) if ok else None
    except Exception as e:
        print(f"thumbnail: JPEG conversion failed, sending the PNG: {e}")
        return None


def make_frame(view_id, max_w, max_h, previous_digest):
    """(digest, frame) for a window; frame is None when the picture is the same as before."""
    digest, png = take_thumbnail(view_id, max_w, max_h)
    if digest == previous_digest:
        return digest, None
    return digest, struct.pack(">I", view_id) + (thumbnail_to_jpeg(png) or png)


def clamp_int(value, low, high, default):
    try:
        return max(low, min(int(value), high))
    except (TypeError, ValueError):
        return default


@app.route("/api/windows")
async def api_windows():
    """Every window on outputs allowed for this phone."""
    device = g.device
    try:
        return jsonify(
            await asyncio.get_running_loop().run_in_executor(None, list_windows, device)
        )
    except JffError as e:
        return jsonify({"error": str(e)}), 502


def _focus_window(view_id, device=None):
    view = next((v for v in jff.windows() if v["id"] == view_id), None)
    if view is None:
        raise JffError(f"no window with id {view_id}")
    if not window_allowed_for_device(view, device):
        raise JffError("window output is not allowed for this device")
    # `focus` switches workspace and leaves the overview, but does not bring a minimized window back
    if view.get("minimized"):
        jff.unminimize(view_id)
    jff.focus(view_id)


@app.route("/api/windows/<int:view_id>/focus", methods=["POST"])
async def api_window_focus(view_id):
    """Raise a window and give it the keyboard."""
    device = g.device
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, _focus_window, view_id, device
        )
    except JffError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"status": "focused", "id": view_id})


async def force_wanted():
    data = await request.get_json(silent=True)
    return isinstance(data, dict) and data.get("force") is True


@app.route("/api/windows/<int:view_id>/close", methods=["POST"])
async def api_window_close(view_id):
    """Close a window, a frozen one runs again for that. `{"force": true}` ends its process.
    `{"closed": false}`: it is still there, it may ask something first."""
    device, force = g.device, await force_wanted()

    def find():
        view = next((v for v in jff.windows() if v["id"] == view_id), None)
        if view is None:
            return None
        if not window_allowed_for_device(view, device):
            raise JffError("window output is not allowed for this device")
        if security.is_private(view.get("app_id") or "", PRIVATE_APPS):
            raise JffError("this window is private")
        return view

    try:
        closed = await asyncio.get_running_loop().run_in_executor(
            None, game_play.close_window, jff, find, force
        )
    except JffError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"closed": closed})


@app.websocket("/ws/windows")
async def windows_stream():
    """The window list and live thumbnails, for as long as the app keeps this open.

    Nothing is drawn while no app is connected here: closing the window screen closes the socket
    and jff is left alone. Query: w, h (the box a picture must fit, px), fps (pictures per
    second per window, up to 24).

    With `once=1` each window is drawn a single time (when the app first shows it) and then left
    alone: the window list is a menu, and a live picture of every window costs jff more than a
    phone needs (it makes the compositor, and its pointer, stutter). To watch a window, view it or
    play it: those use the GPU streams.

    Server -> app: text `{"windows": [...]}` whenever the list changes, and binary frames
    `4 bytes window id (big endian) + JPEG` whenever a window looks different (once: once).
    App -> server: text `{"visible": [ids]}`, the windows on screen; only those are drawn.

    One window at a time is asked of jff, and the next round only starts when the last one has
    gone out, so a slow phone or a slow jff slows the stream down instead of piling up requests.
    """
    if not ip_in_allowed_range(websocket.remote_addr):
        await websocket.close(code=1000)
        return

    device = g.device
    security.notify_watching(device)

    max_w = clamp_int(websocket.args.get("w"), THUMB_MIN, THUMB_MAX, 480)
    max_h = clamp_int(websocket.args.get("h"), THUMB_MIN, THUMB_MAX, 300)
    fps = clamp_int(websocket.args.get("fps"), 1, STREAM_FPS_MAX, 6)
    frame_time = 1.0 / fps
    once = websocket.args.get("once") in ("1", "true")
    loop = asyncio.get_running_loop()
    done = {}  # once: window id -> tries so far; a window is left alone after a picture, or two failures

    visible = None  # None until the app says which ones it shows: then all of them

    @copy_current_websocket_context
    async def listen():
        nonlocal visible
        while True:
            message = await websocket.receive()
            try:
                ids = json.loads(message).get("visible")
                if isinstance(ids, list):
                    visible = {int(i) for i in ids}
            except (ValueError, TypeError, AttributeError):
                pass

    listener = asyncio.ensure_future(listen())
    lagwatch.windows_streams += 1
    digests = {}  # window id -> digest of its last picture
    due = {}  # window id -> when to look at it next (monotonic)
    still = {}  # window id -> rounds in a row it did not change
    sent_list = None
    next_list = 0.0
    sid = server_control.register_session(device, "windows", websocket.remote_addr)
    try:
        while True:
            started = time.monotonic()

            # revoked (or no longer allowed to see windows) while the screen is open: stop at once
            if not security.session_valid(
                devices, device["id"], security.VIEW, websocket.remote_addr
            ):
                await websocket.close(code=1008)
                return

            if started >= next_list:
                next_list = started + STREAM_LIST_INTERVAL
                try:
                    windows = await loop.run_in_executor(None, list_windows, device)
                except JffError as e:
                    await websocket.send(json.dumps({"error": str(e)}))
                    windows = None
                if windows is not None and windows != sent_list:
                    sent_list = windows
                    await websocket.send(json.dumps({"windows": windows}))
                    alive = {w["id"] for w in windows}
                    for table in (digests, due, still, done):
                        for gone in set(table) - alive:
                            del table[gone]

            for view in sent_list or []:
                view_id = view["id"]
                now = time.monotonic()
                if view.get("private"):
                    continue  # a private app's window is never captured
                if visible is not None and view_id not in visible:
                    continue
                if due.get(view_id, 0.0) > now:
                    continue
                if once and (view_id in digests or done.get(view_id, 0) >= 2):
                    continue
                try:
                    digest, frame = await loop.run_in_executor(
                        None, make_frame, view_id, max_w, max_h, digests.get(view_id)
                    )
                except (JffError, OSError, KeyError):
                    done[view_id] = done.get(view_id, 0) + 1
                    due[view_id] = time.monotonic() + STREAM_FAILED_PAUSE
                    continue
                digests[view_id] = digest
                if once:
                    if frame is not None:
                        await websocket.send(frame)
                    await asyncio.sleep(0.05)  # let jff breathe between two pictures
                    continue
                if frame is None:
                    still[view_id] = still.get(view_id, 0) + 1
                else:
                    still[view_id] = 0
                    await websocket.send(frame)
                idle = still[view_id] >= 3
                due[view_id] = time.monotonic() + (
                    STREAM_IDLE_INTERVAL if idle else frame_time
                )

            await asyncio.sleep(
                0.25 if once else max(0.01, frame_time - (time.monotonic() - started))
            )
    finally:
        server_control.unregister_session(sid)
        lagwatch.windows_streams -= 1
        listener.cancel()


# --- gaming mode: one window as an H.264 stream ----------------------------------------------------

# what the app may ask for: the box the picture must fit (px), frames per second, bitrate (kbps)
GAME_SIZE_MIN, GAME_SIZE_MAX = 320, 3840
GAME_FPS_MAX = 144
GAME_BITRATE_MIN, GAME_BITRATE_MAX = 500, 100000
GAME_CODECS = ("auto", "vaapi", "x264")
GAME_VIDEO = ("av1", "hevc", "h264")
HDR_PEAK_MIN, HDR_PEAK_MAX = 100, 10000  # cd/m², what jff takes
# a blocked read per running stream: its own threads, so a game cannot starve the thumbnails
game_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jfremote-game")
# a phone that plays a game: its frames, and looks at the windows meanwhile
play_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="jfremote-play")
# the phone cast: one thread reads jff's lines, one writes the phone's frames
mirror_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jfremote-mirror")
MIRROR_MAX_MESSAGE = (
    4 * 1024 * 1024 + 64
)  # jff enforces the real frame limit, this only guards memory


def window_stream_permitted(device_id, view_id):
    """Verify the device still exists and the window is still on an allowed output."""
    device = devices.get(device_id)
    if device is None:
        return False
    view = next((v for v in jff.windows() if v["id"] == view_id), None)
    if view is None:
        return False
    if security.is_private(view.get("app_id") or "", PRIVATE_APPS):
        return False
    return window_allowed_for_device(view, device)


def wanted_video(text):
    """What the app can decode, the best first, from its `video=av1,hevc,h264`. Older apps say nothing."""
    video = [word for word in (text or "").split(",") if word in GAME_VIDEO]
    return tuple(dict.fromkeys([*video, "h264"])) if video else ()


def wanted_hdr(text):
    """The peak of the phone's screen in cd/m² from its `hdr=`, 0 when it wants no HDR."""
    peak = clamp_int(text, 0, HDR_PEAK_MAX, 0)
    return max(peak, HDR_PEAK_MIN) if peak else 0


def wanted_channels(text):
    """2, 6 (5.1) or 8 (7.1) channels of sound."""
    return int(text) if text in ("6", "8") else 2


def open_game_stream(
    view_id,
    max_w,
    max_h,
    fps,
    bitrate,
    codec,
    device=None,
    phone_scale=None,
    phone_full=False,
    video=(),
    hdr=False,
):
    """Ask jff to encode a window (blocking: run in a thread). Private or disallowed-output windows are never streamed."""
    view = next((v for v in jff.windows() if v["id"] == view_id), None)
    if view is None:
        raise JffError(f"no window with id {view_id}")
    if not window_allowed_for_device(view, device):
        raise JffError("window output is not allowed for this device")
    if security.is_private(view.get("app_id") or "", PRIVATE_APPS):
        raise JffError("this window is private")
    if phone_scale is None:
        return WindowStreamConn(
            view_id, fps, bitrate, (max_w, max_h), codec, video=video, hdr=hdr
        )
    phone_screens.show(
        device["id"], view_id, max_w, max_h, phone_scale, phone_full, fps
    )
    try:
        return WindowStreamConn(
            view_id, fps, bitrate, (max_w, max_h), codec, video=video, hdr=hdr
        )
    except JffError:
        phone_screens.release(device["id"])
        raise


video_endpoint = Endpoint()


async def open_video_link(args, tell, send_slow, need_key):
    """The way for a stream's video. A phone that can take it over UDP says udp=1."""
    link = VideoLink(video_endpoint, tell, send_slow, need_key)
    if args.get("udp") == "1" and await video_endpoint.open(BIND_ADDRESS, jfremote_port):
        await link.offer()
    return link


async def follow_link(conn, client, kbps, link=None):
    """Keep a game stream's bitrate at what the link to the phone takes, `kbps` at most."""
    phone = PhoneSocket.find(client)
    if phone is None:
        return
    rate = RateControl(kbps)
    phone.limit_backlog(kbps)
    fast, told = False, kbps
    try:
        while (seen := phone.read()) is not None:
            if link is not None and link.fast != fast:
                fast = link.fast
                rate.restart()
            if fast:
                wanted = rate.update(time.monotonic(), *link.read(), link.lost_now)
            else:
                wanted = rate.update(time.monotonic(), *seen)
            if wanted is not None:
                phone.limit_backlog(wanted)
                if fast:
                    link.forget_loss()
            video = link.video_part(rate.kbps) if fast else rate.kbps
            if wanted is not None or abs(video - told) > told / 10:
                told = video
                conn.set_bitrate(video)
            await asyncio.sleep(SAMPLE_S)
    finally:
        phone.close()


def limit_streams(kind):
    """A websocket handler that closes at once when the device has MAX_STREAMS of this kind open."""

    def decorate(handler):
        @functools.wraps(handler)
        async def wrapper(*args, **kwargs):
            device_id = g.device["id"]
            if not stream_slots.acquire(device_id, kind):
                await websocket.send(
                    json.dumps(
                        {"error": f"too many {kind} streams open from this device"}
                    )
                )
                await websocket.close(code=1008)
                return
            try:
                return await handler(*args, **kwargs)
            finally:
                stream_slots.release(device_id, kind)

        return wrapper

    return decorate


@app.websocket("/ws/game/<int:view_id>")
@limit_streams("game")
async def game_stream(view_id):
    """A window as video for Gaming Mode, for as long as the app keeps this open.

    Query: w, h (the box the picture must fit, px), fps, bitrate (kbps), codec (auto|vaapi|x264),
    video (what the app can decode, the best first: av1,hevc,h264; without it, H.264), hdr (the peak of
    a screen that shows HDR in cd/m²: a window on an HDR monitor then comes as 10-bit PQ in BT.2020,
    and `stream` says `"hdr": true`).
    phone_scale=N takes the window off the PC's monitors, onto a virtual one of w x h drawn at that
    scale, until this socket has been closed for a few seconds (see phone_screen.py), fullscreen instead of
    maximized with phone_full=1.

    Server -> app: first a text message `{"stream": {width, height, fps, encoder, gpu, video, hdr}}` (or
    `{"error": ...}` and a close), then one binary message per jff frame: the 20 byte header
    `[u32 len][u32 flags][u16 w][u16 h][u64 pts_us]` (big endian, flag 1 = keyframe, 2 = end of
    stream) and the access unit: Annex-B for `video` h264 and hevc, OBUs for av1. Every keyframe
    carries the headers a decoder needs, and jff starts with one. In between `{"pointer_locked": bool}`
    when the game takes hold of the pointer or lets go of it. With cursor=1 also `{"cursor": {width,
    height, hot_x, hot_y, scale, rgba}}` when the cursor changes, which is not in the video: its pixels,
    premultiplied and in base64, `scale` of them for one of the PC's. Null while the game shows none.

    App -> server: the text `keyframe` when the decoder lost its place and needs one.

    With udp=1 there is also `{"udp": {"id", "key"}}`: the frames come over UDP, to the same port, once
    that works (see video_link.py). `{"udp": {"epoch", "from"}}` then says from which frame on, and epoch 0
    that they come here again.

    jff stops encoding when this socket closes. It needs the control permission, like the pad.
    """
    if not ip_in_allowed_range(websocket.remote_addr):
        await websocket.close(code=1000)
        return

    device = g.device
    security.notify_watching(device)
    loop = asyncio.get_running_loop()
    args = websocket.args
    max_w = clamp_int(args.get("w"), GAME_SIZE_MIN, GAME_SIZE_MAX, 1920)
    max_h = clamp_int(args.get("h"), GAME_SIZE_MIN, GAME_SIZE_MAX, 1080)
    fps = clamp_int(args.get("fps"), 1, GAME_FPS_MAX, 60)
    bitrate = clamp_int(args.get("bitrate"), GAME_BITRATE_MIN, GAME_BITRATE_MAX, 8000)
    codec = args.get("codec") if args.get("codec") in GAME_CODECS else "auto"
    phone_scale = None
    if "phone_scale" in args:
        try:
            phone_scale = float(args["phone_scale"])
        except ValueError:
            phone_scale = math.nan
        if not math.isfinite(phone_scale):
            phone_scale = 2.0

    try:
        conn = await loop.run_in_executor(
            game_pool,
            open_game_stream,
            view_id,
            max_w,
            max_h,
            fps,
            bitrate,
            codec,
            device,
            phone_scale,
            args.get("phone_full") == "1",
            wanted_video(args.get("video")),
            wanted_hdr(args.get("hdr")) > 0,
        )
    except JffError as e:
        await websocket.send(json.dumps({"error": str(e)}))
        await websocket.close(code=1011)
        return

    @copy_current_websocket_context
    async def listen():
        # also how a closed socket shows up: only while somebody receives
        while True:
            if await websocket.receive() == "keyframe":
                conn.request_keyframe()

    @copy_current_websocket_context
    async def tell_pointer():
        """Whether the game holds the pointer: a mouse on the phone then turns the view."""
        locked = None  # an older jff does not say
        while True:
            try:
                views = await loop.run_in_executor(None, jff.windows)
            except JffError:
                views = []
            view = next((v for v in views if v["id"] == view_id), {})
            if view.get("pointer_locked", locked) != locked:
                locked = view["pointer_locked"]
                await websocket.send(json.dumps({"pointer_locked": locked}))
            await asyncio.sleep(game_play.LOOK_S)

    async def tell(message):
        await websocket.send(json.dumps(message))

    listener = asyncio.ensure_future(listen())
    follower = link = None
    sid = server_control.register_session(
        device, "game", websocket.remote_addr, detail=f"window #{view_id}"
    )
    pointer = cursor = None
    try:
        link = await open_video_link(args, tell, websocket.send, conn.request_keyframe)
        if conn.info.get("live_bitrate"):  # an older jff keeps the bitrate it started with
            follower = asyncio.ensure_future(
                follow_link(conn, websocket.scope.get("client"), bitrate, link)
            )
        info = conn.info
        await websocket.send(
            json.dumps(
                {
                    "stream": {
                        "width": info.get("width"),
                        "height": info.get("height"),
                        "fps": info.get("fps"),
                        "encoder": info.get("encoder"),
                        "gpu": info.get("gpu"),
                        "video": conn.video,
                        "hdr": conn.hdr,
                    }
                }
            )
        )
        pointer = asyncio.ensure_future(tell_pointer())
        if args.get("cursor") == "1":
            cursor = asyncio.ensure_future(game_play.tell_cursor(jff, tell))
        next_check = 0.0
        while True:
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 1.0
                # revoked or output permission removed while playing: stop at once
                if not security.session_valid(
                    devices, device["id"], security.CONTROL, websocket.remote_addr
                ) or not await loop.run_in_executor(
                    None, window_stream_permitted, device["id"], view_id
                ):
                    await websocket.close(code=1008)
                    return
            try:
                frame, flags = await loop.run_in_executor(game_pool, conn.read_frame)
            except OSError:
                # the window closed (jff ends the stream) or jff went away
                await websocket.send(json.dumps({"error": "The window stream ended"}))
                await websocket.close(code=1000)
                return
            await link.send(frame)
            if flags & 2:  # end of stream
                await websocket.close(code=1000)
                return
    finally:
        server_control.unregister_session(sid)
        listener.cancel()
        if link is not None:
            link.close()
        if pointer is not None:
            pointer.cancel()
        if cursor is not None:
            cursor.cancel()
        if follower is not None:
            follower.cancel()
        conn.close()  # jff stops the encoder when the connection goes (also wakes a blocked read)
        if phone_scale is not None:
            loop.run_in_executor(None, phone_screens.release, device["id"])


async def entered_play(enter):
    """The play that `enter` starts. A phone that is gone before it did leaves it again."""
    loop = asyncio.get_running_loop()
    entering = loop.run_in_executor(None, enter)
    try:
        return await asyncio.shield(entering)
    except asyncio.CancelledError:
        entering.add_done_callback(
            lambda done: done.exception()
            or loop.run_in_executor(None, game_plays.release, done.result())
        )
        raise


@app.websocket("/ws/play/<number>")
@limit_streams("game")
async def play_game(number):
    """Starts a game of `/api/games` on a monitor of its own, w x h, and streams its window in front.

    Query: w, h, fps, bitrate, codec, video, hdr and cursor as `/ws/game` has them (with hdr the monitor is an
    HDR one, up to that peak), sound=6 or 8 to give the game a 5.1 or 7.1 output, freeze=0 to let the game run on when the phone leaves. A phone that comes back gets the game it left.

    Server -> app: `{"waiting": name}` while there is no window, `{"window": {id, app_id, title}}`
    with `{"stream": ...}` and the frames of `/ws/game` for each window that comes to the front (a
    launcher, then the game), `{"pointer_locked": bool}` as there, `{"ended": true}` when the game was closed, or `{"error": why}`.
    App -> server: `keyframe`, and `leave` when the person is done.
    """
    if not ip_in_allowed_range(websocket.remote_addr):
        await websocket.close(code=1000)
        return
    device = g.device
    security.notify_watching(device)
    loop = asyncio.get_running_loop()
    args = websocket.args
    width = clamp_int(args.get("w"), GAME_SIZE_MIN, GAME_SIZE_MAX, 1920)
    height = clamp_int(args.get("h"), GAME_SIZE_MIN, GAME_SIZE_MAX, 1080)
    fps = clamp_int(args.get("fps"), 1, GAME_FPS_MAX, 60)
    bitrate = clamp_int(args.get("bitrate"), GAME_BITRATE_MIN, GAME_BITRATE_MAX, 8000)
    codec = args.get("codec") if args.get("codec") in GAME_CODECS else "auto"
    video = wanted_video(args.get("video"))
    hdr = wanted_hdr(args.get("hdr"))
    sound = wanted_channels(args.get("sound"))
    client = websocket.scope.get("client")
    address = websocket.remote_addr

    def enter():
        game = installed_games.get(number)
        if game is None:
            raise JffError("this game is not installed any more")
        return game_plays.enter(
            device["id"], game, width, height, hdr=hdr, fps=fps, sound=sound
        )

    def open_stream(view_id):
        return open_game_stream(
            view_id,
            width,
            height,
            fps,
            bitrate,
            codec,
            device,
            video=video,
            hdr=hdr > 0,
        )

    def allowed():
        return security.menu_allowed(
            devices.get(device["id"])
        ) and security.session_valid(devices, device["id"], security.CONTROL, address)

    async def follow(conn):
        if conn.info.get("live_bitrate"):
            await follow_link(conn, client, bitrate, link)

    async def send(message):
        if not isinstance(message, dict):
            await link.send(message)
            return
        await websocket.send(json.dumps(message))
        if "stream" in message:
            await link.new_stream()

    try:
        play = await entered_play(enter)
    except JffError as e:
        await send({"error": str(e)})
        await websocket.close(code=1011)
        return
    play.freeze = args.get("freeze") != "0"
    show = game_play.Show(
        game_plays, play, send, open_stream, follow, allowed, play_pool
    )
    left = False
    link = None

    @copy_current_websocket_context
    async def listen():
        nonlocal left
        while True:
            word = await websocket.receive()
            if word == "keyframe":
                show.request_keyframe()
            elif word == "leave":
                left = True

    listener = asyncio.ensure_future(listen())
    cursor = None
    if args.get("cursor") == "1":
        cursor = asyncio.ensure_future(
            game_play.tell_cursor(
                jff, send, hand=lambda: game_plays.hand(device["id"])
            )
        )
    sid = server_control.register_session(
        device, "game", address, detail=play.game.name
    )
    try:
        link = await open_video_link(args, send, websocket.send, show.request_keyframe)
        why = await show.run()
        left = True
        if why is not None:
            await send({"error": why} if why else {"ended": True})
        await websocket.close(code=1008 if why is None else 1000)
    finally:
        server_control.unregister_session(sid)
        listener.cancel()
        if link is not None:
            link.close()
        if cursor is not None:
            cursor.cancel()
        loop.run_in_executor(
            None, game_plays.leave if left else game_plays.release, play
        )


@app.websocket("/ws/screen")
@limit_streams("game")
async def browser_screen():
    """A virtual monitor for a browser, w x h, all of it streamed (see web_screen).

    Query: w, h, scale, fps, bitrate and video (as `/ws/game` has it), and game=ID to play one of
    `/api/games` on it. A browser that comes back finds the windows it left.

    Server -> page: `{"stream": ...}` and the frames of `/ws/game`, `{"window": {id, app_id, title}}`
    for the window in front (null for none), `{"notice": text}`, `{"ended": true}` when the game was
    closed, `{"error": why}`. Page -> server: `keyframe`, `leave`, and `open DESKTOP-ID` for an
    application. The pointer and the keys go over `/ws`.
    """
    if not ip_in_allowed_range(websocket.remote_addr):
        await websocket.close(code=1000)
        return
    device = g.device
    security.notify_watching(device)
    loop = asyncio.get_running_loop()
    args = websocket.args
    width = clamp_int(args.get("w"), GAME_SIZE_MIN, GAME_SIZE_MAX, 1920)
    height = clamp_int(args.get("h"), GAME_SIZE_MIN, GAME_SIZE_MAX, 1080)
    scale = clamp_int(args.get("scale"), 100, 300, 100) / 100
    fps = clamp_int(args.get("fps"), 1, GAME_FPS_MAX, 60)
    bitrate = clamp_int(args.get("bitrate"), GAME_BITRATE_MIN, GAME_BITRATE_MAX, 15000)
    number = args.get("game")
    client = websocket.scope.get("client")
    address = websocket.remote_addr

    def enter():
        if not number:
            desk = game_library.Game(
                key=f"screen:{device['id']}", name="Screen", store="PC", command=[]
            )
            return game_plays.enter(device["id"], desk, width, height, scale)
        game = installed_games.get(number)
        if game is None:
            raise JffError("this game is not installed any more")
        return game_plays.enter(device["id"], game, width, height)

    def allowed():
        return security.menu_allowed(
            devices.get(device["id"])
        ) and security.session_valid(devices, device["id"], security.CONTROL, address)

    async def send(message):
        await websocket.send(
            json.dumps(message) if isinstance(message, dict) else message
        )

    try:
        play = await entered_play(enter)
    except JffError as e:
        await send({"error": str(e)})
        await websocket.close(code=1011)
        return
    left = False
    conn = listener = follower = None
    sid = server_control.register_session(
        device, "game", address, detail=play.game.name
    )
    try:
        try:
            conn = await loop.run_in_executor(
                play_pool,
                lambda: WindowStreamConn(
                    0,
                    fps,
                    bitrate,
                    (width, height),
                    output=play.output,
                    video=wanted_video(args.get("video")),
                ),
            )
        except JffError as e:
            await send({"error": str(e)})
            await websocket.close(code=1011)
            return

        @copy_current_websocket_context
        async def listen():
            nonlocal left
            while True:
                word, _, rest = str(await websocket.receive()).partition(" ")
                if word == "keyframe":
                    conn.request_keyframe()
                elif word == "leave":
                    left = True
                elif word == "open":
                    name = rest.removesuffix(".desktop")
                    if not DESKTOP_ID.match(name):
                        continue
                    try:
                        await loop.run_in_executor(None, game_plays.open, play, name)
                    except JffError as e:
                        await send({"notice": f"Not started: {e}"})

        keys_ = ("width", "height", "fps", "encoder", "gpu")
        stream = {key: conn.info.get(key) for key in keys_}
        await send({"stream": {**stream, "video": conn.video}})
        listener = asyncio.ensure_future(listen())
        if conn.info.get("live_bitrate"):
            follower = asyncio.ensure_future(follow_link(conn, client, bitrate))
        why = await web_screen.Screen(
            game_plays,
            play,
            send,
            conn,
            allowed,
            lambda app_id: security.is_private(app_id, PRIVATE_APPS),
            play_pool,
        ).run()
        if why == "":
            left = True
            await send({"ended": True})
        elif why:
            await send({"error": why})
        await websocket.close(code=1008 if why is None else 1000)
    finally:
        server_control.unregister_session(sid)
        for task in (listener, follower):
            if task is not None:
                task.cancel()
        if conn is not None:
            conn.close()
        loop.run_in_executor(
            None, game_plays.leave if left else game_plays.release, play
        )


@app.websocket("/ws/mirror")
@limit_streams("mirror")
async def mirror_stream():
    """The phone's screen as a window on the PC (jff's `phone-cast`), for as long as the app keeps this open.

    Query: title (the window's title), fullscreen=1.

    Server -> app: first text `{"mirror": {"ok": true}}` (or `{"error": ...}` and a close), then text
    `{"keyframe": true}` whenever jff wants a keyframe, and `{"error": ...}` before a close.
    App -> server: binary messages, each one jff frame, copied to jff unchanged:
    `[u32 len][u32 flags][u16 w][u16 h][u64 pts_us]` (big endian, flag 1 = keyframe, 2 = end) and one
    Annex-B access unit; every keyframe starts with SPS + PPS. Sound travels the same way: a frame
    with flag 4 holds raw PCM (48 kHz, signed 16 bit little endian, stereo, 20 ms or so) and jff
    plays it. It is just more bytes here, no flag is looked at.

    Nothing is decoded here. Closing this socket closes the window, closing the window closes this
    socket. It needs the control permission (it opens a window on the PC).
    """
    if not ip_in_allowed_range(websocket.remote_addr):
        await websocket.close(code=1000)
        return

    device = g.device
    security.notify_watching(device)
    loop = asyncio.get_running_loop()
    title = websocket.args.get("title") or "Phone"
    fullscreen = websocket.args.get("fullscreen") == "1"

    try:
        conn = await loop.run_in_executor(mirror_pool, CastConn, title, fullscreen)
    except JffError as e:
        await websocket.send(json.dumps({"error": str(e)}))
        await websocket.close(code=1011)
        return

    sid = server_control.register_session(
        device, "mirror", websocket.remote_addr, detail="phone screen"
    )

    @copy_current_websocket_context
    async def from_jff():
        while True:
            try:
                line = await loop.run_in_executor(mirror_pool, conn.read_line)
            except OSError:
                # the window was closed on the PC (or jff went away)
                await websocket.send(
                    json.dumps({"error": "The window was closed on the PC"})
                )
                await websocket.close(code=1000)
                return
            if line.strip() == "idr":
                await websocket.send(json.dumps({"keyframe": True}))

    @copy_current_websocket_context
    async def watch_permission():
        while True:
            await asyncio.sleep(1.0)
            if not security.session_valid(
                devices, device["id"], security.CONTROL, websocket.remote_addr
            ):
                await websocket.close(code=1008)
                return

    tasks = [
        asyncio.ensure_future(from_jff()),
        asyncio.ensure_future(watch_permission()),
    ]
    try:
        await websocket.send(json.dumps({"mirror": {"ok": True}}))
        while True:
            data = await websocket.receive()
            if not isinstance(data, (bytes, bytearray)):
                continue  # the app sends frames only
            if len(data) > MIRROR_MAX_MESSAGE:
                await websocket.close(code=1009)
                return
            try:
                await loop.run_in_executor(mirror_pool, conn.write, bytes(data))
            except OSError:
                await websocket.send(
                    json.dumps({"error": "The window was closed on the PC"})
                )
                await websocket.close(code=1000)
                return
    finally:
        server_control.unregister_session(sid)
        for task in tasks:
            task.cancel()
        conn.close()  # jff closes the window when the connection goes


_freeze_lock = threading.Lock()


def set_window_frozen(view_id, frozen, device=None):
    """Freeze (or thaw) the app behind a window, only when it is not already as asked.

    jff only has `toggle-freeze`, so the state is read first, and under a lock so two asks for the
    same window cannot undo each other. A window that is gone is not an error: the game ended.
    Blocking: run in a thread.
    """
    with _freeze_lock:
        view = next((v for v in jff.windows() if v["id"] == view_id), None)
        if view is None:
            return
        if not window_allowed_for_device(view, device):
            raise JffError("window output is not allowed for this device")
        if security.is_private(view.get("app_id") or "", PRIVATE_APPS):
            raise JffError("this window is private")
        if bool(view.get("frozen")) != bool(frozen):
            jff.toggle_freeze(view_id)


def audio_target(view_id, device=None):
    """The window's process, app id and title for its sound (blocking: run in a thread)."""
    view = next((v for v in jff.windows() if v["id"] == view_id), None)
    if view is None:
        raise JffError(f"no window with id {view_id}")
    if not window_allowed_for_device(view, device):
        raise JffError("window output is not allowed for this device")
    if security.is_private(view.get("app_id") or "", PRIVATE_APPS):
        raise JffError("this window is private")
    window_audio.check_tools()
    return int(view.get("pid") or 0), view.get("app_id") or "", view.get("title") or ""


@app.websocket("/ws/audio/<int:view_id>")
@limit_streams("audio")
async def audio_stream(view_id):
    """The sound of a window for Gaming Mode, for as long as the app keeps this open.

    Query: codec=opus, and with it channels=6 or 8 for surround. Without it, stereo PCM.

    Server -> app: first a text message `{"audio": {rate, channels, format}}` (or `{"error": ...}`
    and a close), then binary messages. `format` s16le: raw PCM, 16 bit little endian, interleaved, a
    few milliseconds each. `format` opus: a packet of 10 ms each, `head` is the OpusHead in hex, which
    puts the channels in the order FL FR FC LFE BL BR SL SR. Nothing is sent while the window is silent. It needs the control
    permission, like `/ws/game`, and private windows are never captured.
    """
    if not ip_in_allowed_range(websocket.remote_addr):
        await websocket.close(code=1000)
        return

    device = g.device
    loop = asyncio.get_running_loop()
    try:
        pid, app_id, title = await loop.run_in_executor(
            None, audio_target, view_id, device
        )
    except (JffError, window_audio.AudioError) as e:
        await websocket.send(json.dumps({"error": str(e)}))
        await websocket.close(code=1011)
        return

    @copy_current_websocket_context
    async def listen():
        # nothing is asked of the app, but a closed socket only shows up while somebody receives
        while True:
            await websocket.receive()

    listener = asyncio.ensure_future(listen())
    opus = None
    channel_map = window_audio.STEREO
    if websocket.args.get("codec") == "opus":
        try:
            opus = opus_sound.OpusEncoder(wanted_channels(websocket.args.get("channels")))
            channel_map = opus_sound.VORBIS[opus.channels]
        except opus_sound.OpusError as e:
            print(f"sound: {e}")  # as PCM then
    audio = window_audio.WindowAudio(
        pid, app_id, title, channel_map, game_plays.sink(device["id"], view_id)
    )
    sid = server_control.register_session(
        device, "audio", websocket.remote_addr, detail=f"window #{view_id}"
    )
    try:
        info = {"rate": window_audio.RATE, "channels": len(channel_map), "format": "s16le"}
        if opus:
            info |= {"format": "opus", "head": opus.head.hex()}
        await websocket.send(json.dumps({"audio": info}))
        audio.start()
        next_check = heard = 0.0
        while True:
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 1.0
                # revoked or output permission removed while listening: stop at once
                if not security.session_valid(
                    devices, device["id"], security.CONTROL, websocket.remote_addr
                ) or not await loop.run_in_executor(
                    None, window_stream_permitted, device["id"], view_id
                ):
                    await websocket.close(code=1008)
                    return
            chunk = audio.take()
            if opus is None:
                packets = [chunk] if chunk else []
            elif chunk:
                heard = now
                packets = opus.encode(chunk)
            else:
                packets = opus.flush() if now - heard > window_audio.STALE else []
            for packet in packets:
                await websocket.send(packet)
            await asyncio.sleep(window_audio.TICK)
    finally:
        server_control.unregister_session(sid)
        listener.cancel()
        audio.close()  # stops the recordings (parec) of this window
        if opus:
            opus.close()


# --- dragging windows: hold a modifier and the left button while the pointer moves --------------

DRAG_MODIFIERS = ("super", "alt", "ctrl", "shift")
DRAG_IDLE_SECONDS = (
    30  # a drag nobody moves is let go (the phone may be gone without a goodbye)
)
# What is held down right now, None when no drag is going: a modifier (a window drag, with the
# left button) or PLAIN_DRAG, the left button alone (drawing, drag and drop in view mode).
drag_modifier = None
PLAIN_DRAG = "button"


def _drag_press(modifier):
    # jff refuses to hold what is already held (a drag left over from a crashed server, say), and
    # both releases are safe to run when nothing is held
    jff.click_release("left")
    if modifier == PLAIN_DRAG:
        jff.click_hold("left")
        return
    jff.release_key(modifier)
    jff.hold_key(modifier)
    try:
        jff.click_hold("left")
    except Exception:
        jff.release_key(modifier)
        raise


def _drag_release(modifier):
    # the button first (the window drops), then the modifier, the modifier is let go even if jff
    # refuses the button
    try:
        jff.click_release("left")
    finally:
        if modifier != PLAIN_DRAG:
            jff.release_key(modifier)


async def start_drag(modifier):
    global drag_modifier
    if modifier != PLAIN_DRAG and modifier not in DRAG_MODIFIERS:
        raise ValueError(f"modifier must be one of {', '.join(DRAG_MODIFIERS)}")
    if drag_modifier is not None:
        await stop_drag()
    await (
        mover.settle()
    )  # the pointer has to be where the user left it before the button goes down
    await asyncio.get_running_loop().run_in_executor(None, _drag_press, modifier)
    drag_modifier = modifier
    mover.last_move = time.monotonic()
    asyncio.ensure_future(_drag_watchdog())


async def stop_drag():
    """Drop the window: wait for the last pointer move, then let go of the button and the modifier."""
    global drag_modifier
    modifier, drag_modifier = drag_modifier, None
    if modifier is None:
        return
    try:
        await mover.settle()  # the window ends where the last move put the pointer
    finally:
        await asyncio.get_running_loop().run_in_executor(None, _drag_release, modifier)


async def _drag_watchdog():
    while drag_modifier is not None:
        await asyncio.sleep(2)
        if (
            drag_modifier is not None
            and time.monotonic() - mover.last_move > DRAG_IDLE_SECONDS
        ):
            print("drag: the pointer did not move for a while, letting go")
            try:
                await stop_drag()
            except Exception as e:
                print(f"drag: could not let go: {e}")
            return


ACTIVE_CLIENTS = {}
ACTIVE_CLIENTS_LOCK = threading.Lock()
JFREMOTE_CLIENTS_FILE = (
    Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "jfremote_clients.json"
)
CLIENT_METADATA_FILE = security.state_dir() / "client_metadata.json"


def resolve_arp_mac(ip):
    """Look up a peer's MAC address from the kernel ARP/neighbor table. Blocking."""
    if not ip or ip in ("127.0.0.1", "::1") or ip.startswith("127."):
        return None
    try:
        with open("/proc/net/arp", "r", encoding="utf-8") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[0] == ip:
                    mac = parts[3].lower()
                    if mac != "00:00:00:00:00:00" and parts[2] != "0x0":
                        return mac
    except OSError:
        pass
    try:
        res = subprocess.run(
            ["ip", "neigh", "show", ip],
            capture_output=True,
            text=True,
            timeout=1,
        )
        match = re.search(r"\blladdr\s+([0-9a-fA-F:]{17})\b", res.stdout)
        if match:
            return match.group(1).lower()
    except Exception:
        pass
    return None


def bt_peer_mac():
    """Best-effort lookup of the connected Bluetooth phone's MAC address. Blocking."""
    for obj in (bluetooth_service, bluetooth):
        if obj is None:
            continue
        for attr in ("peer_mac", "client_mac", "connected_mac"):
            val = getattr(obj, attr, None)
            mac = val() if callable(val) else val
            if isinstance(mac, str) and mac:
                return mac.lower()
    try:
        res = subprocess.run(
            ["bluetoothctl", "devices", "Connected"],
            capture_output=True,
            text=True,
            timeout=1,
        )
        match = re.search(r"\bDevice\s+([0-9a-fA-F:]{17})\b", res.stdout)
        if match:
            return match.group(1).lower()
    except Exception:
        pass
    return None


def _device_permissions(device, client_ip=""):
    perms = device.get("permissions")
    if isinstance(perms, str) and perms in ("view", "control"):
        return perms
    if isinstance(perms, (list, tuple, set)):
        return "control" if "control" in perms else "view"
    if security.session_valid(
        devices, device["id"], security.CONTROL, client_ip or "127.0.0.1"
    ):
        return "control"
    return "view"


def _snapshot_active_clients():
    with ACTIVE_CLIENTS_LOCK:
        entries = list(ACTIVE_CLIENTS.values())
    by_id = {}
    for entry in entries:
        by_id[entry["id"]] = dict(entry)
    return list(by_id.values())


def _write_json_atomic(path, payload):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    except OSError as e:
        print(f"jfremote: could not write {path}: {e}")


def persist_client_metadata(token_id, client_info):
    """Save per-device metadata and refresh the runtime client state file."""
    try:
        existing = {}
        if CLIENT_METADATA_FILE.exists():
            existing = json.loads(CLIENT_METADATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            existing = {}
        existing[str(token_id)] = {
            "name": client_info.get("name"),
            "model": client_info.get("model"),
            "transport": client_info.get("transport"),
            "client_ip": client_info.get("client_ip"),
            "mac": client_info.get("mac"),
            "last_seen": client_info.get("last_seen"),
            "allowed_outputs": list(client_info.get("allowed_outputs") or []),
        }
        _write_json_atomic(CLIENT_METADATA_FILE, existing)
    except Exception as e:
        print(f"jfremote: failed persisting client metadata: {e}")
    _write_json_atomic(JFREMOTE_CLIENTS_FILE, {"clients": _snapshot_active_clients()})


def _push_clients_sync(clients):
    _write_json_atomic(JFREMOTE_CLIENTS_FILE, {"clients": clients})
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    candidates = []
    env_sock = os.environ.get("JFSHELL_SOCKET")
    if env_sock:
        candidates.append(Path(env_sock))
    candidates.extend(
        [
            runtime_dir / "jfshell.sock",
            runtime_dir / "jfshell-ipc.sock",
            runtime_dir / "jfshell" / "ipc.sock",
            *sorted(runtime_dir.glob("jfshell*.sock")),
        ]
    )
    message = (
        json.dumps(
            {
                "command": "jfremote_client_update",
                "args": {"clients": clients},
            }
        )
        + "\n"
    ).encode("utf-8")

    seen = set()
    for sock_path in candidates:
        if sock_path in seen or not sock_path.is_socket():
            continue
        seen.add(sock_path)
        try:
            # the message names every paired phone that is connected (model, IP, MAC): only a
            # jfshell run by this user may get it, not whatever sits at a path in /tmp
            with connect_unix(str(sock_path), timeout=1.0, what="jfshell") as sock:
                sock.sendall(message)
            return
        except OSError:  # includes UntrustedPeerError: try the next candidate
            continue


async def push_clients_to_jfshell():
    clients = _snapshot_active_clients()
    await asyncio.get_running_loop().run_in_executor(None, _push_clients_sync, clients)


def clear_active_clients():
    with ACTIVE_CLIENTS_LOCK:
        ACTIVE_CLIENTS.clear()
    _write_json_atomic(JFREMOTE_CLIENTS_FILE, {"clients": []})


THEME_POLL_SECONDS = 2


async def follow_theme():
    """Tell this phone the colours of jff, now and whenever they change."""
    watch = jff_theme.ThemeWatch(jff)
    loop = asyncio.get_running_loop()
    while True:
        try:
            changed, theme = await loop.run_in_executor(None, watch.poll)
        except Exception as e:
            print(f"theme: {e}")
            changed = False
        if changed:
            try:
                await websocket.send(json.dumps({"theme": theme}))
            except Exception:
                return  # the phone went away meanwhile
        await asyncio.sleep(THEME_POLL_SECONDS)


async def follow_notes():
    """Tell this phone when a note changed, with the number of the change: it syncs then."""
    watch = notes_sync.NotesWatch(notes_store)
    loop = asyncio.get_running_loop()
    while True:
        try:
            cursor = await loop.run_in_executor(None, watch.poll)
        except Exception as e:
            print(f"notes: {e}")
            cursor = None
        if cursor is not None:
            try:
                await websocket.send(json.dumps({"notes": cursor}))
            except Exception:
                return  # the phone went away meanwhile
        await asyncio.sleep(THEME_POLL_SECONDS)


class PadRumble:
    """The vibration of the virtual gamepads on its way to one phone, only the newest of each."""

    def __init__(self):
        self._loop = asyncio.get_running_loop()
        self._changed = asyncio.Event()
        self._motors = {}  # player -> (strong, weak, until)
        self._due = {}  # player -> when to tell the phone

    def set(self, player, strong, weak, until):
        def apply():
            self._motors[player] = (strong, weak, until)
            self._due[player] = 0.0
            self._changed.set()

        try:
            self._loop.call_soon_threadsafe(apply)
        except RuntimeError:
            pass  # jfremote is stopping

    async def follow(self):
        """Sends `{"rumble": [strong, weak, ms, player]}` (motors 0 to 255). The phone stops by itself
        after `ms`, so a vibration that goes on is said again, and one whose end got lost does not."""
        while True:
            wait = max(0.0, min(self._due.values()) - time.monotonic()) if self._due else None
            try:
                await asyncio.wait_for(self._changed.wait(), wait)
            except asyncio.TimeoutError:
                pass
            self._changed.clear()
            now = time.monotonic()
            for player in [p for p, at in self._due.items() if at <= now]:
                del self._due[player]
                strong, weak, until = self._motors[player]
                left = until - now
                on = left > 0 and (strong or weak)
                if on and left > RUMBLE_MAX_S:
                    self._due[player] = now + RUMBLE_MAX_S * 0.75
                ms = int(min(left, RUMBLE_MAX_S) * 1000) if on else 0
                motors = [-(-m // 257) if on else 0 for m in (strong, weak)]
                await websocket.send(json.dumps({"rumble": [*motors, ms, player]}))
            await asyncio.sleep(0.015)  # games set it with every frame


RUMBLE_MAX_S = 2.0
pad_seats = PadSeats(keys)


def rumble_changed(player, strong, weak, seconds):
    if (user := pad_seats.user(player)) is not None:
        phone, number = user
        until = math.inf if seconds is None else time.monotonic() + seconds
        phone.set(number, strong, weak, until)


async def pad_player(number, plays=True):
    """The PC's player for one of this phone's, None when it has no place. The phone is told who
    somebody new is: `{"pad_player": [number, player]}`."""
    seat = pad_seats.take(g.rumble, g.device["id"], number, plays)
    if seat is None:
        return None
    player, new = seat
    if new:
        await websocket.send(json.dumps({"pad_player": [number, player]}))
    return player


keys.on_rumble = rumble_changed


@app.websocket("/ws")
async def handle_client():
    # what this phone asked of the monitors is held until this socket closes
    g.scale_session = uuid.uuid4().hex
    g.touch = virtual_touch.TouchSession()
    phone = g.device["id"]
    g.held = web_screen.Held(
        player_seat.PhoneInput(lambda: game_plays.hand(phone) or keys)
    )
    sid = server_control.register_session(g.device, "control", websocket.remote_addr)
    try:
        await websocket_session(sid)
    finally:
        if g.get("theme_task") is not None:
            g.theme_task.cancel()
        if g.get("notes_task") is not None:
            g.notes_task.cancel()
        if g.get("rumble_task") is not None:
            g.rumble_task.cancel()
            try:
                pad_seats.let_go(g.rumble)
            except Exception as e:
                print(f"gamepad: could not let go: {e}")
            asyncio.get_running_loop().call_later(PADS_STAY_S + 1, pad_seats.close_spare)
        g.touch.close()  # jff cancels the fingers that were still down
        try:
            g.held.release()
        except Exception as e:
            print(f"keys: could not let go: {e}")
        with ACTIVE_CLIENTS_LOCK:
            ACTIVE_CLIENTS.pop(sid, None)
        asyncio.create_task(push_clients_to_jfshell())
        server_control.unregister_session(sid)
        scales.release(g.scale_session)
        layers.release(g.scale_session)
        # a phone that leaves mid-drag (screen off, wifi gone) must not leave keys held down
        if drag_modifier is not None:
            try:
                await stop_drag()
            except Exception as e:
                print(f"drag: could not let go: {e}")


jff_ping_tasks = (
    set()
)  # running `jff_ping` answers (a task nobody holds can be collected)


async def websocket_session(session_id):
    client_ip = websocket.remote_addr

    # close the connection if the ip isn't whitin the allowed range
    if not ip_in_allowed_range(client_ip):
        await websocket.close(code=1000)
        return

    device = g.device
    token_id = device["id"]
    token_name = device.get("name") or "Phone"
    token_permissions = _device_permissions(device, client_ip)

    def _register_initial_client():
        peer_ip = client_ip or ""
        is_bt = (BLUETOOTH and bluetooth.in_bluetooth_range(peer_ip)) or peer_ip in (
            "127.0.0.1",
            "::1",
        )
        transport = "bluetooth" if is_bt else "network"
        mac = resolve_arp_mac(peer_ip) if transport == "network" else bt_peer_mac()
        live_dev = devices.get(token_id) or device
        entry = {
            "id": token_id,
            "name": token_name,
            "permissions": token_permissions,
            "connected": True,
            "mode": "touchpad",
            "transport": transport,
            "client_ip": peer_ip,
            "mac": mac,
            "model": token_name,
            "last_seen": time.time(),
            "allowed_outputs": list(live_dev.get("allowed_outputs") or []),
        }
        with ACTIVE_CLIENTS_LOCK:
            ACTIVE_CLIENTS[session_id] = entry

    await asyncio.get_running_loop().run_in_executor(None, _register_initial_client)
    asyncio.create_task(push_clients_to_jfshell())
    g.theme_task = asyncio.ensure_future(
        copy_current_websocket_context(follow_theme)()
    )
    if PHONE_NOTES:
        g.notes_task = asyncio.ensure_future(
            copy_current_websocket_context(follow_notes)()
        )
    g.rumble = PadRumble()
    g.rumble_task = asyncio.ensure_future(
        copy_current_websocket_context(g.rumble.follow)()
    )

    while True:
        try:
            # Receive a message from the WebSocket client
            message = await websocket.receive()
            lagwatch.arrival('"move_cursor' in message)
            # revoked, or no longer allowed to control, since the last message: nothing more is run
            if not security.session_valid(
                devices, device["id"], security.CONTROL, client_ip
            ):
                await websocket.close(code=1008)
                break
            # move_cursor, move_cursor_rel and get_cursor_position come many times a second from the touchpad and the air mouse: no log line
            # set_clipboard and type_text carry what was copied or dictated, press_key what was typed
            # (a password, key by key) and upload_file a whole file: none of it must end up in the log
            if (
                '"move_cursor"' not in message
                and '"move_cursor_rel"' not in message
                and '"mouse_rel"' not in message
                and '"get_cursor_position"' not in message
                and '"ping"' not in message
                and '"window_pointer"' not in message
                and '"window_pointer_drag"' not in message
                and '"window_touch"' not in message
                and '"jff_ping"' not in message
                and '"gamepad_state"' not in message
                and '"gamepad_button"' not in message
                and '"gamepad_motion"' not in message
                and '"gamepad_touch"' not in message
                and '"set_clipboard"' not in message
                and '"type_text"' not in message
                and '"press_key"' not in message
                and '"key_event"' not in message
                and '"screen_pointer"' not in message
                and '"screen_button"' not in message
                and '"upload_file"' not in message
            ):
                print(f"Received message: {message}")

            try:
                data = json.loads(message)
                command = data.get("command")
                args = data.get("args", [])

                if command is None:
                    await websocket.send(json.dumps({"error": "Command not specified"}))
                    continue

                # the menu's commands need the menu permission, read from the stored device so
                # that turning it off applies to a phone that is connected right now
                if command in security.MENU_COMMANDS and not security.menu_allowed(
                    devices.get(token_id) or device
                ):
                    security.log_event(
                        f"refused device={token_name!r} ws command {command!r}: menu access is off"
                    )
                    await websocket.send(
                        json.dumps({"error": "menu access is off for this device"})
                    )
                    continue

                if command == "client_info":
                    if isinstance(args, dict):
                        info = args
                    elif isinstance(args, list) and args and isinstance(args[0], dict):
                        info = args[0]
                    else:
                        info = {}

                    def _update_client_info():
                        peer_ip = client_ip or ""
                        is_bt = (
                            BLUETOOTH and bluetooth.in_bluetooth_range(peer_ip)
                        ) or peer_ip in ("127.0.0.1", "::1")
                        transport = info.get("transport") or (
                            "bluetooth" if is_bt else "network"
                        )
                        resolved_ip = info.get("client_ip") or peer_ip
                        mac = info.get("mac") or (
                            resolve_arp_mac(peer_ip)
                            if transport == "network"
                            else bt_peer_mac()
                        )
                        live_dev = devices.get(token_id) or device
                        record = {
                            "id": token_id,
                            "name": token_name,
                            "permissions": token_permissions,
                            "connected": True,
                            "mode": info.get("mode", "touchpad"),
                            "transport": transport,
                            "client_ip": resolved_ip,
                            "mac": mac,
                            "model": info.get("model") or token_name,
                            "last_seen": time.time(),
                            "allowed_outputs": list(
                                live_dev.get("allowed_outputs") or []
                            ),
                        }
                        with ACTIVE_CLIENTS_LOCK:
                            ACTIVE_CLIENTS[session_id] = record
                        persist_client_metadata(token_id, record)

                    await asyncio.get_running_loop().run_in_executor(
                        None, _update_client_info
                    )
                    asyncio.create_task(push_clients_to_jfshell())
                    await websocket.send(json.dumps({"status": "ok"}))
                    continue

                # lag diagnosis: the phone's round trip probe, answered at once (it waits in line behind the moves)
                if command == "ping":
                    await websocket.send(json.dumps({"pong": args[0] if args else 0}))
                    continue

                # the app's connection test: a `ping` to jff itself, timed here. It runs beside the
                # message loop, so a slow jff does not hold the moves behind it
                if command == "jff_ping":
                    token = args[0] if args else 0
                    loop = asyncio.get_running_loop()

                    @copy_current_websocket_context
                    async def answer_jff_ping(token=token):
                        started = time.monotonic()
                        try:
                            await loop.run_in_executor(None, jff.ping)
                            reply = {
                                "jff_pong": token,
                                "jff_ms": round((time.monotonic() - started) * 1000, 2),
                            }
                        except Exception as e:
                            reply = {"jff_pong": token, "failed": str(e)}
                        try:
                            await websocket.send(json.dumps(reply))
                        except Exception:
                            pass  # the phone went away meanwhile

                    task = asyncio.ensure_future(answer_jff_ping())
                    jff_ping_tasks.add(task)
                    task.add_done_callback(jff_ping_tasks.discard)
                    continue

                # Handle the get_cursor_position command
                if command == "get_cursor_position":
                    # ["quiet"]: the air mouse polls this a few times a second, so no cursor enlarging
                    if "quiet" not in args:
                        # gsettings is slow: keep it off the event loop
                        await asyncio.get_running_loop().run_in_executor(
                            None, enlarge_cursor
                        )
                    try:
                        await mover.idle()  # the answer has to include the moves still on their way to jff
                        cursor_position = list(jff.cursor_position())
                        await websocket.send(json.dumps(cursor_position))
                    except Exception as e:
                        await websocket.send(
                            json.dumps(
                                {"error": f"Failed to get cursor position: {str(e)}"}
                            )
                        )
                    continue

                # The PC's clipboard text to the phone
                if command == "get_clipboard":
                    try:
                        text = await asyncio.get_running_loop().run_in_executor(
                            None, clipboard_read
                        )
                        await websocket.send(json.dumps({"clipboard": text}))
                    except Exception as e:
                        await websocket.send(
                            json.dumps(
                                {"error": f"Failed to read the clipboard: {str(e)}"}
                            )
                        )
                    continue

                # The phone's clipboard text to the PC
                if command == "set_clipboard":
                    text = args[0] if args else None
                    if (
                        not isinstance(text, str)
                        or len(text.encode()) > CLIPBOARD_MAX_BYTES
                    ):
                        await websocket.send(
                            json.dumps({"error": "Clipboard text missing or over 1 MB"})
                        )
                        continue
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            None, clipboard_write, text
                        )
                        await websocket.send(
                            json.dumps({"message": "Clipboard sent to the PC"})
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps(
                                {"error": f"Failed to set the clipboard: {str(e)}"}
                            )
                        )
                    continue

                # Handle the move_cursor command
                # View mode: the pointer at a point of a window, as fractions of its size
                # (0 to 1, from the top left): args are [window id, fx, fy]. The window is looked up
                # here, so a window that was moved or resized in the meantime is still hit.
                if command == "window_pointer":
                    try:
                        view_id, fx, fy = args
                        if not all(
                            isinstance(v, (int, float))
                            and not isinstance(v, bool)
                            and math.isfinite(v)
                            for v in (view_id, fx, fy)
                        ):
                            raise ValueError("numbers expected")
                        rect = await window_rect(int(view_id), device)
                        if rect is None:
                            await websocket.send(
                                json.dumps(
                                    {"error": "The window is gone or not allowed"}
                                )
                            )
                            continue
                        x, y, w, h = rect
                        fx = min(1.0, max(0.0, fx))
                        fy = min(1.0, max(0.0, fy))
                        # no reply on success: a drag sends it many times a second
                        pointer = game_plays.hand(device["id"]) or mover
                        pointer.move(x + fx * (w - 1), y + fy * (h - 1))
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to move cursor: {str(e)}"})
                        )
                    continue

                # The browser page: the pointer on its virtual monitor, args are [fx, fy] from 0 to 1
                if command == "screen_pointer":
                    area = game_plays.area(device["id"])
                    fx, fy = args
                    if area and math.isfinite(fx) and math.isfinite(fy):
                        x, y, w, h = area
                        pointer = game_plays.hand(device["id"]) or mover
                        pointer.move(
                            x + min(1.0, max(0.0, fx)) * (w - 1),
                            y + min(1.0, max(0.0, fy)) * (h - 1),
                        )
                    continue

                # Its mouse buttons and keys, or those of a phone, held and let go: args are [button or code, down]
                if command in ("screen_button", "key_event"):
                    try:
                        what, down = args
                        if command == "key_event":
                            g.held.key(what, bool(down))
                        else:
                            if not game_plays.hand(device["id"]):
                                await mover.settle()  # it lands where the pointer was sent
                            g.held.button(what, bool(down))
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to press: {str(e)}"})
                        )
                    continue

                if command == "release_keys":
                    g.held.release()
                    continue

                # View mode: hold the left button while the finger is down on the window, for
                # drawing with a pen or drag and drop. Args are [window id, fx, fy, phase], phase
                # is "start" (pointer to the point, button down), "move" (pointer follows) or "end"
                # (button up, fx and fy are not used). No modifier is held: that is `drag_start`.
                if command == "window_pointer_drag":
                    try:
                        view_id, fx, fy, phase = args
                        if phase not in ("start", "move", "end"):
                            raise ValueError("phase must be start, move or end")
                        hand = game_plays.hand(device["id"])
                        if phase == "end":
                            g.held.button(0, False)  # held by "start" in a game with its own seat
                            # only a drag of this kind: a window drag from the touch area stays
                            if drag_modifier == PLAIN_DRAG:
                                await stop_drag()
                            continue
                        if phase == "move" and not hand and drag_modifier != PLAIN_DRAG:
                            continue  # a move that arrives after the end
                        if not all(
                            isinstance(v, (int, float))
                            and not isinstance(v, bool)
                            and math.isfinite(v)
                            for v in (view_id, fx, fy)
                        ):
                            raise ValueError("numbers expected")
                        rect = await window_rect(int(view_id), device)
                        if rect is None:
                            if phase == "move":
                                await (
                                    stop_drag()
                                )  # the window is gone: do not keep the button down
                            await websocket.send(
                                json.dumps(
                                    {"error": "The window is gone or not allowed"}
                                )
                            )
                            continue
                        x, y, w, h = rect
                        fx = min(1.0, max(0.0, fx))
                        fy = min(1.0, max(0.0, fy))
                        (hand or mover).move(x + fx * (w - 1), y + fy * (h - 1))
                        if phase == "start" and hand:
                            g.held.button(0, True)
                        elif phase == "start":
                            await start_drag(
                                PLAIN_DRAG
                            )  # waits for the move, then presses
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to drag: {str(e)}"})
                        )
                    continue

                # Direct touch: the phone's fingers as fingers on the window (jff's virtual
                # touchscreen). Args are [window id, phone time in ms, [[phase, finger, fx, fy], ...]]
                # with every finger that changed at that moment, phase is "down", "move" or "up".
                if command == "window_touch":
                    try:
                        view_id, phone_ms, changes = args
                        if type(view_id) is not int or type(phone_ms) is not int:
                            raise ValueError("whole numbers expected")
                        changes = virtual_touch.parse_changes(changes)
                        rect = None
                        if g.touch.needs_rect(view_id, changes):
                            # read again, not taken from window_rect: the last touch may have moved it
                            rect = await asyncio.get_running_loop().run_in_executor(
                                None, _read_window_rect, view_id, device
                            )
                            if rect is None:
                                raise ValueError("the window is gone or not allowed")
                            if not g.touch.ready():
                                await asyncio.get_running_loop().run_in_executor(
                                    None, g.touch.open
                                )
                        # no reply on success: a moving finger sends it many times a second
                        g.touch.apply(view_id, phone_ms, changes, rect)
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to touch: {str(e)}"})
                        )
                    continue

                # Send to phone is over: the window goes back to its monitor without the wait
                if command == "phone_screen_end":
                    await asyncio.get_running_loop().run_in_executor(
                        None, phone_screens.end, device["id"]
                    )
                    continue

                # The phone took the fingers away (a system gesture, the screen was left)
                if command == "window_touch_cancel":
                    g.touch.cancel()
                    continue

                if command == "move_cursor":
                    if len(args) != 2:
                        await websocket.send(
                            json.dumps({"error": "Invalid arguments for move_cursor"})
                        )
                        continue
                    try:
                        x, y = args
                        # no reply on success: it is sent ~100 times a second, only the newest goes to jff
                        mover.move(x, y)
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to move cursor: {str(e)}"})
                        )
                    continue

                # Relative pointer move: args are [dx, dy] in pixels from where the pointer is now
                if command == "move_cursor_rel":
                    try:
                        dx, dy = args
                        if not all(
                            isinstance(v, (int, float))
                            and not isinstance(v, bool)
                            and math.isfinite(v)
                            for v in (dx, dy)
                        ):
                            raise ValueError("numbers expected")
                        # no reply on success, like move_cursor: it is sent ~100 times a second
                        mover.move_rel(dx, dy)
                        enlarge_cursor_soon()
                    except Exception as e:
                        await websocket.send(
                            json.dumps(
                                {
                                    "error": f"Invalid arguments for move_cursor_rel: {str(e)}"
                                }
                            )
                        )
                    continue

                # Camera look in Gaming Mode: args are [dx, dy] as relative motion of a virtual mouse
                # (uinput), which a game that locks the pointer reads as turning. move_cursor_rel
                # sets the pointer's position through jff instead, and a locked game sees a jump.
                if command == "mouse_rel":
                    try:
                        dx, dy = args
                        if not all(
                            isinstance(v, (int, float))
                            and not isinstance(v, bool)
                            and math.isfinite(v)
                            and abs(v) <= 2000
                            for v in (dx, dy)
                        ):
                            raise ValueError("numbers expected")
                        # no reply on success: ~100 a second
                        (game_plays.hand(device["id"]) or keys).mouse_move(dx, dy)
                    except Exception as e:
                        await websocket.send(
                            json.dumps(
                                {"error": f"Invalid arguments for mouse_rel: {str(e)}"}
                            )
                        )
                    continue

                # Gaming Mode: freeze the game when the player leaves it (args: window id, true or
                # false). It is only done when the window is not frozen (or thawed) already.
                # Entering a window thaws it by itself: jff's `focus` thaws a frozen window.
                if command == "window_freeze":
                    try:
                        view_id, frozen = args
                        if isinstance(view_id, bool) or not isinstance(view_id, int):
                            raise ValueError("window id expected")
                        await asyncio.get_running_loop().run_in_executor(
                            None, set_window_frozen, view_id, bool(frozen), device
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps(
                                {"error": f"Failed to freeze the window: {str(e)}"}
                            )
                        )
                    continue

                # Text with characters that have no key (accents, emoji): pasted, see type_text
                if command == "type_text":
                    text = args[0] if args else None
                    if (
                        not isinstance(text, str)
                        or not text
                        or len(text) > TYPE_TEXT_MAX_CHARS
                    ):
                        await websocket.send(
                            json.dumps(
                                {"error": "Text missing or over 2000 characters"}
                            )
                        )
                        continue
                    try:
                        if hand := game_plays.hand(device["id"]):
                            hand.type_text(text)
                            continue
                        await asyncio.get_running_loop().run_in_executor(
                            None, type_text, text
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to type the text: {str(e)}"})
                        )
                    continue

                # Handle the press_key command
                if command == "press_key":
                    if len(args) != 1:
                        await websocket.send(
                            json.dumps({"error": "Invalid arguments for press_key"})
                        )
                        continue
                    try:
                        key = args[0]
                        (game_plays.hand(device["id"]) or keys).press_key(key)
                        await websocket.send(
                            json.dumps({"status": f"Key pressed: {key}"})
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to press key: {str(e)}"})
                        )
                    continue

                # set window fullscreen
                if command == "set_fullscreen":
                    focused = jff.focused()
                    if focused:
                        jff.fullscreen(focused["id"])
                    continue

                if command == "overview":
                    try:
                        jff.toggle_overview()
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to open the overview: {e}"})
                        )
                    continue

                # Handle the execute_script command
                if command == "execute_script":
                    script = args[0] if args else None
                    if not script:
                        await websocket.send(
                            json.dumps({"error": "Script not specified"})
                        )
                        continue

                    # only a .py file that is directly inside scripts/ can run
                    script_path = security.script_path(SCRIPTS_DIR, script)

                    if script_path is None:
                        await websocket.send(json.dumps({"error": "Script not found"}))
                        continue

                    try:
                        # Execute the script
                        subprocess.Popen(
                            ["python", script_path]
                        )  # Runs in background automatically
                        await websocket.send(
                            json.dumps({"message": f"Executed script: {script}"})
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to execute script: {str(e)}"})
                        )
                    continue

                if command == "open_steam_game":
                    app_id = str(args[0]) if args else ""
                    # a Steam app id is a number: anything else would be read as an option of steam
                    if not (
                        app_id.isascii() and app_id.isdigit() and len(app_id) <= 12
                    ):
                        await websocket.send(
                            json.dumps({"error": "Invalid Steam app id"})
                        )
                        continue
                    focused = jff.focused()
                    if focused:
                        jff.close(focused["id"])
                    launch_steam_game_hidden(app_id)
                    await websocket.send(
                        json.dumps(
                            {
                                "status": "success",
                                "message": f"Launching Steam game {app_id}",
                            }
                        )
                    )
                    continue

                # Handle the upload_file command
                if command == "upload_file":
                    if not args or "filename" not in args or "file_data" not in args:
                        await websocket.send(
                            json.dumps({"error": "Invalid arguments for upload_file"})
                        )
                        continue

                    try:
                        # only the plain file name counts: no folder, no ".." can take it out of the upload folder
                        filename = security.safe_filename(args["filename"])
                        if filename is None:
                            raise ValueError("invalid file name")
                        folder = args.get("folder") or ""
                        if not isinstance(folder, str):
                            raise ValueError("invalid folder")

                        # Decode the base64 file data and write it, off the event loop (it can be 10 MB)
                        def store():
                            file_bytes = base64.b64decode(args["file_data"])
                            return save_upload(folder, filename, file_bytes)

                        (
                            saved,
                            directory,
                        ) = await asyncio.get_running_loop().run_in_executor(
                            None, store
                        )

                        await websocket.send(
                            json.dumps(
                                {
                                    "message": f"File uploaded successfully: {saved} (in {directory})"
                                }
                            )
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to upload file: {str(e)}"})
                        )
                    continue

                if command == "close_view":
                    try:
                        # no ID: jff closes the window that has the keyboard
                        jff.close()
                    except Exception as e:
                        await websocket.send(
                            json.dumps(
                                {"error": f"Failed to close the window: {str(e)}"}
                            )
                        )
                    continue

                if command == "open_url":
                    if len(args) != 1:
                        await websocket.send(
                            json.dumps({"error": "Invalid arguments for open_url"})
                        )
                        continue
                    try:
                        url = security.clean_url(args[0])
                    except ValueError:
                        await websocket.send(json.dumps({"error": "Invalid URL"}))
                        continue
                    already_open = focus_if_already_open(url)
                    if already_open:
                        continue
                    if not already_open:
                        try:
                            edge = edge_command(url)
                            jff.spawn_sh(f"killall -9 msedge; {edge}")
                            await asyncio.sleep(2)
                            focused = jff.focused()
                            if focused:
                                jff.fullscreen(focused["id"])
                            await websocket.send(
                                json.dumps({"status": f"Opened URL: {url}"})
                            )
                        except Exception as e:
                            await websocket.send(
                                json.dumps({"error": f"Failed to open URL: {str(e)}"})
                            )
                        continue

                if command == "open_custom_url":
                    if len(args) != 1:
                        await websocket.send(
                            json.dumps({"error": "Invalid arguments for open_url"})
                        )
                        continue
                    try:
                        url = security.clean_url(args[0])
                    except ValueError:
                        await websocket.send(json.dumps({"error": "Invalid URL"}))
                        continue
                    try:
                        edge = edge_command(url)
                        jff.spawn_sh(f"killall -9 msedge; {edge}")
                        await asyncio.sleep(2)
                        focused = jff.focused()
                        if focused:
                            jff.fullscreen(focused["id"])
                        await websocket.send(
                            json.dumps({"status": f"Opened URL: {url}"})
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to open URL: {str(e)}"})
                        )
                    continue

                # Every monitor drawn at this scale until the phone disconnects
                if command == "set_output_scale":
                    try:
                        scale = parse_output_scale(args)
                        applied = await asyncio.get_running_loop().run_in_executor(
                            None, scales.request, g.scale_session, scale
                        )
                        await websocket.send(json.dumps({"output_scale": applied}))
                    except (JffError, ValueError) as e:
                        await websocket.send(
                            json.dumps(
                                {"error": f"Failed to set the output scale: {e}"}
                            )
                        )
                    continue

                # Every panel hidden until the phone disconnects
                if command == "set_hide_layers":
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            None, layers.request, g.scale_session
                        )
                        await websocket.send(json.dumps({"hide_layers": True}))
                    except JffError as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to hide the panels: {e}"})
                        )
                    continue

                # In the WebSocket handler section of jfremote.py
                if command == "get_config_value":
                    try:
                        # Load the config file
                        config = {}
                        for config_path in config_paths:
                            try:
                                with open(config_path, "rb") as f:
                                    config = tomllib.load(f)
                                break
                            except FileNotFoundError:
                                continue

                        # Send back the relevant values
                        response = {
                            "touchpad_speed": config.get("touchpad_speed"),
                            "scroll_speed": config.get("scroll_speed"),
                            "phone_screen": True,
                            "gamepads": MAX_PADS,
                            # whether they can have motion and a touchpad (/dev/uhid)
                            "gamepad_motion": keys.dualsense_supported(),
                            # whether `window_touch` works with the jff that is running
                            "window_touch": await asyncio.get_running_loop().run_in_executor(
                                None, virtual_touch.supported
                            ),
                            # whether jfshell's notes can be synced
                            "notes": PHONE_NOTES
                            and await asyncio.get_running_loop().run_in_executor(
                                None, notes_store.supported
                            ),
                        }
                        await websocket.send(json.dumps(response))
                    except Exception as e:
                        await websocket.send(json.dumps({"error": str(e)}))
                    continue

                # Mouse wheel through jff's `scroll DIRECTION N`: args are [direction, notches]
                if command == "scroll":
                    try:
                        direction = args[0]
                        notches = int(args[1]) if len(args) > 1 else 1
                        hand = game_plays.hand(device["id"])
                        if hand and direction in ("up", "down", "left", "right"):
                            hand.scroll(direction, max(1, min(notches, 1000)))
                        elif direction in ("up", "down"):
                            scroller.add(direction, max(1, min(notches, 1000)))
                        else:  # left / right: rare, sent as they come
                            await asyncio.get_running_loop().run_in_executor(
                                None, jff.scroll, direction, notches
                            )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to scroll: {str(e)}"})
                        )
                    continue

                # The size of the cursor while the pointer moves: args are [size in px]
                if command == "set_cursor_size":
                    try:
                        set_temporary_cursor_size(args[0])
                    except Exception as e:
                        await websocket.send(
                            json.dumps(
                                {"error": f"Failed to set the cursor size: {str(e)}"}
                            )
                        )
                    continue

                # Zoom the screen with jff's magnifier: args are [percent], negative to zoom out
                if command == "zoom":
                    try:
                        percent = int(args[0])
                        await asyncio.get_running_loop().run_in_executor(
                            None, jff.zoom, percent
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to zoom: {str(e)}"})
                        )
                    continue

                # Window drag: hold [modifier] + left button, the pointer moves with move_cursor
                if command == "drag_start":
                    try:
                        modifier = args[0] if args else "super"
                        await start_drag(modifier)
                        await websocket.send(
                            json.dumps({"status": f"Dragging ({modifier})"})
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to start the drag: {str(e)}"})
                        )
                    continue

                if command == "drag_stop":
                    try:
                        await stop_drag()
                        await websocket.send(json.dumps({"status": "Dropped"}))
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to let go: {str(e)}"})
                        )
                    continue

                # Handle the click_button command
                if command == "click_button":
                    if len(args) != 2:
                        await websocket.send(
                            json.dumps({"error": "Invalid arguments for click_button"})
                        )
                        continue
                    try:
                        button, action = args
                        if hand := game_plays.hand(device["id"]):
                            if action == "full":
                                hand.click(button)
                            else:  # let go when the phone goes away
                                number = web_screen.BUTTONS.index(button)
                                g.held.button(number, action == "press")
                        elif action == "full" and button in JFF_CLICKS:
                            # the click goes on another connection: the moves before it come first
                            await mover.settle()
                            jff.click(JFF_CLICKS[button])
                        else:
                            await (
                                mover.settle()
                            )  # a held button starts where the pointer was sent
                            keys.click(button, action)
                        await websocket.send(
                            json.dumps(
                                {"status": f"Button clicked: {button} ({action})"}
                            )
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Failed to click button: {str(e)}"})
                        )
                    continue

                if command == "volup":
                    VolumeControl().volup()
                    continue
                if command == "voldown":
                    VolumeControl().voldown()
                    continue

                if command == "gamepad_button":
                    if len(args) not in (2, 3):
                        await websocket.send(
                            json.dumps(
                                {"error": "Invalid arguments for gamepad_button"}
                            )
                        )
                        continue
                    try:
                        pressed = int(args[1])
                        player = await pad_player(int(args[2]) if len(args) == 3 else 0, bool(pressed))
                        if player is not None:
                            keys.gamepad_button(args[0], pressed, player)
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Gamepad button failed: {str(e)}"})
                        )
                    continue

                if command == "gamepad_state":
                    if len(args) not in (8, 9):
                        await websocket.send(
                            json.dumps({"error": "Invalid arguments for gamepad_state"})
                        )
                        continue
                    try:
                        player = await pad_player(int(args[8]) if len(args) == 9 else 0, any(args[:8]))
                        if player is not None:
                            keys.gamepad_state(*args[:8], player)
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Gamepad state failed: {str(e)}"})
                        )
                    continue

                # [dualsense, player]: the controller that this player has now
                # [phone's clock in us, 3 of the gyro in degrees/s, 3 of the accelerometer in m/s2, player]
                # [finger 0 or 1, down, x, y from 0 to 1, player]: on the controller's touchpad
                if command in ("gamepad_plug", "gamepad_motion", "gamepad_touch"):
                    try:
                        *rest, number = args
                        player = await pad_player(number)
                        if player is None:
                            continue
                        if command == "gamepad_plug":
                            (dualsense,) = rest
                            keys.gamepad_plug(dualsense, player)
                        elif command == "gamepad_motion":
                            phone_us, *turn = (float(value) for value in rest)
                            if len(turn) != 6 or not all(map(math.isfinite, turn)):
                                raise ValueError("it needs 3 of the gyro and 3 of the accelerometer")
                            keys.gamepad_motion(phone_us, turn[:3], turn[3:], player)
                        else:
                            finger, down, x, y = rest
                            keys.gamepad_touch(finger, down, float(x), float(y), player)
                    except Exception as e:
                        await websocket.send(json.dumps({"error": f"{command} failed: {e}"}))
                    continue

                if command == "gamepad_reset":
                    # the game was left, or the controller of the player in args went away: it can come
                    # back, unless a 1 follows
                    try:
                        left = not args or args[1:] == [1]
                        pad_seats.let_go(g.rumble, int(args[0]) if args else None, left)
                        pad_seats.close_spare()
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"error": f"Gamepad reset failed: {str(e)}"})
                        )
                    continue

                await websocket.send(
                    json.dumps({"error": f"Unknown command: {command}"})
                )

            except json.JSONDecodeError as e:
                await websocket.send(json.dumps({"error": f"Invalid JSON: {str(e)}"}))

        except Exception as e:
            print(f"WebSocket error: {e}")
            await websocket.close(code=1000)
            break


if __name__ == "__main__":
    print(f"jfremote on https://{BIND_ADDRESS}:{jfremote_port}")
    print(f"certificate fingerprint (sha256): {CERT_FINGERPRINT}")
    if not devices.all():
        print("No phone is paired yet: run `python jfremote.py pair`")
    if not keys.dualsense_supported():
        print("Gamepads have no gyro and touchpad: /dev/uhid is not allowed, see Setup in the README")
    try:
        app.run(
            host=BIND_ADDRESS,
            port=jfremote_port,
            certfile=str(CERT_FILE),
            keyfile=str(KEY_FILE),
        )
    finally:
        keys.close()
