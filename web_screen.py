"""The page a browser opens on this server: the PC's apps and games on a virtual monitor of their own.

A `Screen` is one browser watching its monitor: it sends the pictures of jff's `output-stream` and
tells which window is in front. The page itself is in static/web.
"""

import asyncio
import time

from jff_ipc import JffError

LOOK_S = 0.25

HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' https: data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cache-Control": "no-cache",
}

# KeyboardEvent.code, the place of a key, as the kernel names it. The PC's layout says what it types.
KEYS = {
    **{f"Key{c}": f"KEY_{c}" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
    **{f"Digit{n}": f"KEY_{n}" for n in range(10)},
    **{f"Numpad{n}": f"KEY_KP{n}" for n in range(10)},
    **{f"F{n}": f"KEY_F{n}" for n in range(1, 25)},
    "Escape": "KEY_ESC",
    "Backspace": "KEY_BACKSPACE",
    "Tab": "KEY_TAB",
    "Enter": "KEY_ENTER",
    "Space": "KEY_SPACE",
    "Minus": "KEY_MINUS",
    "Equal": "KEY_EQUAL",
    "BracketLeft": "KEY_LEFTBRACE",
    "BracketRight": "KEY_RIGHTBRACE",
    "Backslash": "KEY_BACKSLASH",
    "Semicolon": "KEY_SEMICOLON",
    "Quote": "KEY_APOSTROPHE",
    "Backquote": "KEY_GRAVE",
    "Comma": "KEY_COMMA",
    "Period": "KEY_DOT",
    "Slash": "KEY_SLASH",
    "IntlBackslash": "KEY_102ND",
    "IntlRo": "KEY_RO",
    "IntlYen": "KEY_YEN",
    "CapsLock": "KEY_CAPSLOCK",
    "NumLock": "KEY_NUMLOCK",
    "ScrollLock": "KEY_SCROLLLOCK",
    "ShiftLeft": "KEY_LEFTSHIFT",
    "ShiftRight": "KEY_RIGHTSHIFT",
    "ControlLeft": "KEY_LEFTCTRL",
    "ControlRight": "KEY_RIGHTCTRL",
    "AltLeft": "KEY_LEFTALT",
    "AltRight": "KEY_RIGHTALT",
    "MetaLeft": "KEY_LEFTMETA",
    "MetaRight": "KEY_RIGHTMETA",
    "ContextMenu": "KEY_COMPOSE",
    "ArrowUp": "KEY_UP",
    "ArrowDown": "KEY_DOWN",
    "ArrowLeft": "KEY_LEFT",
    "ArrowRight": "KEY_RIGHT",
    "Home": "KEY_HOME",
    "End": "KEY_END",
    "PageUp": "KEY_PAGEUP",
    "PageDown": "KEY_PAGEDOWN",
    "Insert": "KEY_INSERT",
    "Delete": "KEY_DELETE",
    "PrintScreen": "KEY_SYSRQ",
    "Pause": "KEY_PAUSE",
    "NumpadAdd": "KEY_KPPLUS",
    "NumpadSubtract": "KEY_KPMINUS",
    "NumpadMultiply": "KEY_KPASTERISK",
    "NumpadDivide": "KEY_KPSLASH",
    "NumpadDecimal": "KEY_KPDOT",
    "NumpadComma": "KEY_KPCOMMA",
    "NumpadEnter": "KEY_KPENTER",
    "NumpadEqual": "KEY_KPEQUAL",
}
BUTTONS = ("BTN_LEFT", "BTN_MIDDLE", "BTN_RIGHT", "BTN_SIDE", "BTN_EXTRA")


class Held:
    """The keys and buttons one browser holds, let go when it goes away."""

    def __init__(self, keys):
        self._input = keys
        self._keys = set()
        self._buttons = set()

    def key(self, code, down):
        name = KEYS.get(code)
        if name is None:
            return
        if down:
            self._keys.add(name)
        elif name not in self._keys:
            return
        else:
            self._keys.discard(name)
        self._input.key(name, down)

    def button(self, number, down):
        if type(number) is not int or not 0 <= number < len(BUTTONS):
            raise ValueError("bad button")
        name = BUTTONS[number]
        if down:
            self._buttons.add(name)
        elif name not in self._buttons:
            return
        else:
            self._buttons.discard(name)
        self._input.click(name, "press" if down else "release")

    def release(self):
        held, self._keys = self._keys, set()
        buttons, self._buttons = self._buttons, set()
        for name in held:
            self._input.key(name, False)
        for name in buttons:
            self._input.click(name, "release")


class Screen:
    """One browser in front of the monitor of `play`.

    `send` takes a dict or the bytes of a frame, `allowed()` says whether it may still watch and
    `private(app_id)` whether a window must not be seen. What blocks runs in `pool`.
    """

    def __init__(self, plays, play, send, conn, allowed, private, pool):
        self._plays, self._play, self._send, self._conn = plays, play, send, conn
        self._allowed, self._private, self._pool = allowed, private, pool

    async def run(self):
        """Until the game is over (why, "" when it was closed) or it may not watch any more (None)."""
        pictures = asyncio.ensure_future(self._pictures())
        watcher = asyncio.ensure_future(self._watch())
        try:
            await asyncio.wait((pictures, watcher), return_when=asyncio.FIRST_COMPLETED)
            return (watcher if watcher.done() else pictures).result()
        finally:
            pictures.cancel()
            watcher.cancel()
            self._conn.close()  # also wakes a blocked read

    async def _blocking(self, call, *args):
        return await asyncio.get_running_loop().run_in_executor(self._pool, call, *args)

    async def _pictures(self):
        while True:
            try:
                frame, flags = await self._blocking(self._conn.read_frame)
            except OSError:
                return "The picture stopped"
            if flags & 2:
                return "The picture stopped"
            await self._send(frame)

    async def _watch(self):
        shown, checked = 0, 0.0
        while True:
            try:
                if time.monotonic() - checked > 1.0:
                    checked = time.monotonic()
                    if not await self._blocking(self._allowed):
                        return None
                    await self._blocking(self._plays.measure, self._play)
                view = await self._blocking(self._plays.front, self._play)
                if view and self._private(view.get("app_id") or ""):
                    await self._blocking(self._plays.put_away, view["id"])
                    await self._send({"notice": "This app is private on the PC"})
                    view = None
                if view is None and not self._play.desk:
                    over = await self._blocking(self._plays.over, self._play)
                    if over is not None:
                        return over
            except JffError as err:
                return f"jff does not answer: {err}"
            now = view and (view["id"], view.get("title"))
            if now != shown:
                shown = now
                await self._send(
                    {
                        "window": view
                        and {key: view.get(key) for key in ("id", "app_id", "title")}
                    }
                )
            await asyncio.sleep(LOOK_S)
