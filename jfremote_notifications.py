"""The phone's notifications, shown on the PC's desktop.

jfconnect's notification service posts each notification the phone shows to `/api/phone_notification`
(the control permission, like everything that is not the window list). This module cleans what came
over the network and shows it with `notify-send`, the same way jfremote's own notices go
(`jfremote_security.notify`), or over D-Bus when it brings pictures. The text is neither stored nor
logged: it is the phone's private messages. The pictures have to be files for the desktop to show
them, so they are kept for a few days in a folder only the user can read.
"""

import base64
import binascii
import hashlib
import html
import os
import re
import shutil
import subprocess
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

import jfremote_security as security

APP_MAX = 60
TITLE_MAX = 120
TEXT_MAX = 600

# pictures: bytes and pixels a side. A small file can unpack to an enormous picture, so the size
# written in it is read before anything opens it
PICTURE_BYTES = 48 * 1024
PICTURE_SIDE = 1024
# the desktop's history shows them again: kept this long, and never more than this many
PICTURE_DAYS = 7
PICTURES_KEPT = 300

# how many notifications one phone may show in RATE_WINDOW seconds: a chat app that spams, or a
# bug that posts in a loop, must not bury the desktop
RATE_LIMIT = 30
RATE_WINDOW = 60

# control characters (a newline is kept in the text), and the ones that turn text around (a title
# that reads backwards, or hides what follows it)
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
_BIDI = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def clean(value, limit, keep_newlines=False):
    """`value` made safe to show: a string without control characters, cut to `limit` characters."""
    if not isinstance(value, str):
        return ""
    value = _BIDI.sub("", _CONTROL.sub(" ", value))
    if keep_newlines:
        lines = [" ".join(line.split()) for line in value.split("\n")]
        value = "\n".join(lines).strip()
    else:
        value = " ".join(value.split())
    if len(value) > limit:
        value = value[: limit - 1].rstrip() + "\u2026"
    return value


def parse(payload):
    """The notification in a request body: {"app", "title", "text"} cleaned, or None when it is empty or not an object."""
    if not isinstance(payload, dict):
        return None
    title = clean(payload.get("title"), TITLE_MAX)
    text = clean(payload.get("text"), TEXT_MAX, keep_newlines=True)
    if not title and not text:
        return None
    note = {
        "app": clean(payload.get("app"), APP_MAX) or "Phone",
        "title": title,
        "text": text,
    }
    # a picture that is not good is left out, the words still count
    for key in ("icon", "picture"):
        data = decode_picture(payload.get(key))
        if data:
            note[key] = data
    return note


def picture_size(data):
    """(kind, width, height) of a PNG or a JPEG, read from its header. None for anything else."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if data[12:16] != b"IHDR" or len(data) < 24:
            return None
        return (
            "png",
            int.from_bytes(data[16:20], "big"),
            int.from_bytes(data[20:24], "big"),
        )
    if data[:2] != b"\xff\xd8":
        return None
    at = 2
    while at + 9 <= len(data) and data[at] == 0xFF:
        marker = data[at + 1]
        # the frame header (C4, C8 and CC are in the same range and are something else)
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return (
                "jpg",
                int.from_bytes(data[at + 7 : at + 9], "big"),
                int.from_bytes(data[at + 5 : at + 7], "big"),
            )
        if marker == 0xDA:
            return None
        at += 2 + int.from_bytes(data[at + 2 : at + 4], "big")
    return None


def decode_picture(value):
    """The bytes of a picture sent as URL-safe base64, None unless it is a small PNG or JPEG."""
    if not isinstance(value, str) or not value or len(value) > PICTURE_BYTES * 4 // 3 + 4:
        return None
    try:
        data = base64.b64decode(value, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return None
    found = picture_size(data)
    if found is None or not all(0 < side <= PICTURE_SIDE for side in found[1:]):
        return None
    return data


def pictures_dir():
    return security.state_dir() / "notification-pictures"


def save_picture(data, folder=None, now=None):
    """Keeps a picture and gives its path. The same picture (a contact's face) is one file."""
    folder = Path(folder) if folder else pictures_dir()
    now = time.time() if now is None else now
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = f"{hashlib.sha256(data).hexdigest()[:32]}.{picture_size(data)[0]}"
    path = folder / name
    if not path.exists():
        # under another name first: the desktop never sees half a picture
        part = folder / f"{name}.{threading.get_ident()}.part"
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(data)
        os.replace(part, path)
    os.utime(path, (now, now))
    return path


def forget_old_pictures(folder=None, now=None):
    """Deletes the pictures not used for PICTURE_DAYS, and the oldest ones over PICTURES_KEPT."""
    folder = Path(folder) if folder else pictures_dir()
    now = time.time() if now is None else now
    found = []
    try:
        for path in folder.iterdir():
            found.append((path.stat().st_mtime, path))
    except OSError:
        return
    found.sort(key=lambda item: item[0], reverse=True)
    for index, (used, path) in enumerate(found):
        if index >= PICTURES_KEPT or now - used > PICTURE_DAYS * 86400:
            try:
                path.unlink()
            except OSError:
                pass


class RateLimiter:
    """At most `limit` notifications in `window` seconds for each phone."""

    def __init__(self, limit=RATE_LIMIT, window=RATE_WINDOW):
        self.limit = limit
        self.window = window
        self._seen = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, device_id, now):
        """True (and counted) when `device_id` may show one more notification at time `now`."""
        with self._lock:
            seen = self._seen[device_id]
            while seen and now - seen[0] >= self.window:
                seen.popleft()
            if len(seen) >= self.limit:
                return False
            seen.append(now)
            return True

    def wait(self, device_id, now):
        """Seconds until `device_id` may show another one (0 when it may now)."""
        with self._lock:
            seen = self._seen[device_id]
            while seen and now - seen[0] >= self.window:
                seen.popleft()
            if len(seen) < self.limit:
                return 0
            return max(1, int(self.window - (now - seen[0])) + 1)


def command(note, exe):
    """The notify-send command line for `note`. Everything from the phone comes after `--` or inside one argument."""
    summary = note["title"] or note["app"]
    return [
        exe,
        f"--app-name={note['app']}",
        "--hint=string:x-jfremote-source:phone",
        "--",
        summary,
        # the body is markup for most notification servers: the phone's text is only ever text
        html.escape(note["text"]),
    ]


def notify_with_pictures(note, icon, picture):
    """Shows `note` with its pictures, straight over D-Bus.

    notify-send has one option for both, and what it means (the icon or the large picture) changed
    between its versions.
    """
    from gi.repository import Gio, GLib

    hints = {"x-jfremote-source": GLib.Variant("s", "phone")}
    if picture:
        hints["image-path"] = GLib.Variant("s", str(picture))
    name = "org.freedesktop.Notifications"
    Gio.bus_get_sync(Gio.BusType.SESSION, None).call_sync(
        name,
        "/org/freedesktop/Notifications",
        name,
        "Notify",
        GLib.Variant(
            "(susssasa{sv}i)",
            (
                note["app"],
                0,
                str(icon or ""),
                note["title"] or note["app"],
                html.escape(note["text"]),
                [],
                hints,
                -1,
            ),
        ),
        None,
        Gio.DBusCallFlags.NONE,
        5000,
        None,
    )


def show(
    note,
    which=shutil.which,
    run=subprocess.run,
    with_pictures=notify_with_pictures,
    folder=None,
):
    """Show `note` on the desktop. False when notify-send is not installed, True when it was started."""
    exe = which("notify-send")
    if not exe:
        return False

    def work():
        if note.get("icon") or note.get("picture"):
            try:
                icon, picture = (
                    save_picture(note[key], folder) if note.get(key) else None
                    for key in ("icon", "picture")
                )
                with_pictures(note, icon, picture)
                forget_old_pictures(folder)
                return
            except Exception as e:
                # the words matter more: shown without the pictures. What went wrong, never the message
                print(f"Notification shown without its pictures: {type(e).__name__}")
        try:
            run(
                command(note, exe),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    threading.Thread(target=work, daemon=True).start()
    return True
