"""The phone's notifications, shown on the PC's desktop.

jfconnect's notification service posts each notification the phone shows to `/api/phone_notification`
(the control permission, like everything that is not the window list). This module cleans what came
over the network and shows it with `notify-send`, the same way jfremote's own notices go
(`jfremote_security.notify`). Nothing is stored and the text is never logged: it is the phone's
private messages.
"""

import html
import re
import shutil
import subprocess
import threading
from collections import defaultdict, deque

APP_MAX = 60
TITLE_MAX = 120
TEXT_MAX = 600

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
    return {
        "app": clean(payload.get("app"), APP_MAX) or "Phone",
        "title": title,
        "text": text,
    }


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


def show(note, which=shutil.which, run=subprocess.run):
    """Show `note` on the desktop. False when notify-send is not installed, True when it was started."""
    exe = which("notify-send")
    if not exe:
        return False
    args = command(note, exe)

    def work():
        try:
            run(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    threading.Thread(target=work, daemon=True).start()
    return True
