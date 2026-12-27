"""A window on a monitor of its own, as big as the phone's screen (jff's `output create`).

The window leaves the PC's monitors for a virtual one while the phone shows it, and goes back when the
phone is done. What it takes to put it back is kept in a file, so a server that was killed does it the
next time it starts.
"""

import json
import os
import threading
import time

from jff_ipc import JffError, create_output

SIDE_MIN, SIDE_MAX = 320, 3840
SCALE_MIN, SCALE_MAX = 1.0, 4.0
SETTLE_SECONDS = 1.0


class PhoneScreens:
    """One window per phone. Every method blocks: run it in a thread, `release` aside."""

    def __init__(self, jff, state_file, restore_delay=4.0):
        self._jff = jff
        self._file = state_file
        self._delay = restore_delay
        self._lock = threading.RLock()
        self._screens = {}  # phone -> what `_send` made
        self._timers = {}

    def start(self):
        """Put back what an earlier run left on a phone's screen."""
        with self._lock:
            try:
                left = json.loads(self._file.read_text())
            except (OSError, ValueError):
                return
            for screen in left if isinstance(left, list) else []:
                try:
                    self._put_back(screen)
                except (KeyError, TypeError) as err:
                    print(f"phone screen: not put back: {err}")
            self._save()

    def owns(self, phone, view_id):
        """Whether this window is on this phone's screen now."""
        screen = self._screens.get(phone)
        return screen is not None and screen["window"] == view_id

    def show(self, phone, view_id, width, height, scale, full=False, fps=60):
        """Bring a window to the phone, maximized or, for a game, fullscreen (`full`).

        A phone that comes back in time finds it still there.
        """
        width, height = (max(SIDE_MIN, min(SIDE_MAX, int(n))) // 2 * 2 for n in (width, height))
        scale = max(SCALE_MIN, min(SCALE_MAX, float(scale)))
        asked = [width, height, scale, bool(full), int(fps)]
        with self._lock:
            self._cancel(phone)
            screen = self._screens.get(phone)
            if screen is not None:
                if screen["window"] == view_id and screen["asked"] == asked:
                    if any(v["id"] == view_id for v in self._jff.windows()):
                        screen["users"] += 1
                        return
                self._end(phone)
            if any(s["window"] == view_id for s in self._screens.values()):
                raise JffError("this window is on another phone")
            self._screens[phone] = self._send(phone, view_id, *asked)

    def release(self, phone):
        """The phone stopped watching. The window waits a little, the wifi may only have blinked."""
        with self._lock:
            screen = self._screens.get(phone)
            if screen is None:
                return
            screen["users"] = max(0, screen["users"] - 1)
            if screen["users"]:
                return
            self._cancel(phone)
            timer = threading.Timer(self._delay, self._settle, (phone, screen))
            timer.daemon = True
            self._timers[phone] = timer
            timer.start()

    def end(self, phone):
        """The person is done: the window goes back at once."""
        with self._lock:
            self._cancel(phone)
            if phone in self._screens:
                self._end(phone)

    def shutdown(self):
        with self._lock:
            for phone in list(self._screens):
                self._cancel(phone)
                self._end(phone)

    def _settle(self, phone, screen):
        with self._lock:
            if self._screens.get(phone) is screen and not screen["users"]:
                self._timers.pop(phone, None)
                self._end(phone)

    def _cancel(self, phone):
        timer = self._timers.pop(phone, None)
        if timer is not None:
            timer.cancel()

    def _end(self, phone):
        screen = self._screens.pop(phone)
        self._put_back(screen)
        self._save()

    def _window(self, view_id):
        return next((v for v in self._jff.windows() if v["id"] == view_id), None)

    def _try(self, line):
        try:
            return self._jff.request(line)
        except JffError as err:
            print(f"phone screen: {line}: {err}")
            return None

    def _pointer(self):
        try:
            return self._jff.cursor_position()
        except JffError:
            return None

    @staticmethod
    def _inside(at, view):
        if at is None or view.get("x") is None or view.get("y") is None:
            return False
        dx, dy = at[0] - view["x"], at[1] - view["y"]
        return 0 <= dx <= view.get("width", 0) and 0 <= dy <= view.get("height", 0)

    def _pointer_back(self, at):
        # jff takes the pointer along with the window, someone may be using it at the PC
        if at is not None:
            self._try(f"move-cursor {round(at[0])} {round(at[1])}")

    def _create(self, width, height, scale, fps):
        """The name of a virtual monitor. A jff that cannot scale one gets a smaller one instead."""
        name = create_output(self._jff, width, height, fps)["output"]
        if scale == 1:
            return name
        reply = self._try(f"output-scale {name} {scale:g}")
        if reply is not None and abs(float(reply.get("scale", 1)) - scale) < 0.05:
            return name
        self._try(f"output remove {name}")
        small = round(width / scale), round(height / scale)
        return create_output(self._jff, *small, fps)["output"]

    def _send(self, phone, view_id, width, height, scale, full, fps):
        view = self._window(view_id)
        if view is None:
            raise JffError(f"no window with id {view_id}")
        if view.get("container"):
            raise JffError("this window is in a tiling container: take it out of it first")
        pointer = self._pointer()
        # also brings its workspace, and a minimized or frozen window, back
        if view.get("minimized"):
            self._jff.unminimize(view_id)
        self._jff.focus(view_id)
        screen = {
            "window": view_id,
            "home": view.get("output"),
            "maximized": bool(view.get("maximized")),
            "fullscreen": bool(view.get("fullscreen")),
            "minimized": bool(view.get("minimized")),
            "sticky": bool(view.get("sticky")),
            "asked": [width, height, scale, full, fps],
            "users": 1,
            "pointer": pointer,
        }
        screen["output"] = self._create(width, height, scale, fps)
        self._screens[phone] = screen
        self._save()
        try:
            if screen["fullscreen"] and not full:
                self._jff.request(f"unfullscreen {view_id}")
            self._jff.request(f"move-to-monitor {screen['output']} {view_id}")
            if not full:
                self._jff.request(f"maximize {view_id}")
            elif not screen["fullscreen"]:
                self._jff.request(f"fullscreen {view_id}")
        except JffError:
            self._end(phone)
            raise
        # or it would go out of the phone's sight when somebody at the PC changes workspace
        if not screen["sticky"]:
            self._try(f"sticky {view_id}")
        self._wait(view, screen["output"])
        self._pointer_back(pointer)
        return screen

    def _wait(self, before, output):
        """Until the app drew itself at its new size, so the stream does not start with the old one."""
        old = (before.get("width"), before.get("height"))
        deadline = time.monotonic() + SETTLE_SECONDS
        while time.monotonic() < deadline:
            view = self._window(before["id"])
            if view is None:
                return
            if view.get("output") == output and (view.get("width"), view.get("height")) != old:
                return
            time.sleep(0.05)

    def _put_back(self, screen):
        pointer = self._pointer()
        view_id, output = screen["window"], screen["output"]
        view = None
        try:
            view = self._window(view_id)
        except JffError as err:
            print(f"phone screen: {err}")
        # a touch leaves the pointer on the phone's screen: then it goes where it was before
        if view is not None and view.get("output") == output and self._inside(pointer, view):
            pointer = screen.get("pointer") or pointer
        # somebody may have moved the window away meanwhile: then it stays where they put it
        if view is not None and view.get("output") == output:
            if view.get("fullscreen"):
                self._try(f"unfullscreen {view_id}")
            if not screen["maximized"]:
                self._try(f"unmaximize {view_id}")
            if screen["home"]:
                self._try(f"move-to-monitor {screen['home']} {view_id}")
            if screen["fullscreen"]:
                self._try(f"fullscreen {view_id}")
        if view is not None and not screen["sticky"]:
            self._try(f"unsticky {view_id}")
        self._try(f"output remove {output}")
        if view is not None and screen["minimized"]:
            self._try(f"minimize {view_id}")
        self._pointer_back(pointer)

    def _save(self):
        try:
            if not self._screens:
                self._file.unlink(missing_ok=True)
                return
            tmp = self._file.with_suffix(".tmp")
            tmp.write_text(json.dumps(list(self._screens.values())))
            os.chmod(tmp, 0o600)
            tmp.replace(self._file)
        except OSError as err:
            print(f"phone screen: could not write {self._file}: {err}")
