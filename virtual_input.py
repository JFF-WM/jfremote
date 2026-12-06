"""Key presses, and mouse buttons the IPC can't click, through uinput.

jff's IPC can't press keys, and its `click` only does a whole left, right or middle click, so
jfremote creates its own keyboard and mouse. jff sees them like any other device. Needs write
access to /dev/uinput (see the README).
"""

import threading

MODIFIERS = {
    "S": "KEY_LEFTSHIFT",
    "C": "KEY_LEFTCTRL",
    "A": "KEY_LEFTALT",
    "W": "KEY_LEFTMETA",
}


class VirtualInputError(Exception):
    pass


def parse_key(spec):
    """ "W-S-KEY_E" -> (["KEY_LEFTMETA", "KEY_LEFTSHIFT"], "KEY_E")."""
    *prefixes, key = spec.split("-")
    if not key or any(p not in MODIFIERS for p in prefixes):
        raise VirtualInputError(f"bad key {spec!r}")
    return [MODIFIERS[p] for p in prefixes], key


def _evdev():
    try:
        import evdev
    except ImportError as err:
        raise VirtualInputError("install python-evdev to send keys and clicks") from err
    return evdev


class VirtualInput:
    def __init__(self):
        self._lock = threading.Lock()
        self._keyboard = None
        self._mouse = None

    def _device(self, kind):
        UInput, ecodes = _evdev().UInput, _evdev().ecodes
        with self._lock:
            if kind == "keyboard" and self._keyboard is None:
                keys = [code for code in ecodes.keys if code < ecodes.BTN_MISC]
                self._keyboard = self._create(
                    UInput, {ecodes.EV_KEY: keys}, "jfremote keyboard"
                )
            if kind == "mouse" and self._mouse is None:
                caps = {
                    ecodes.EV_KEY: [
                        ecodes.BTN_LEFT,
                        ecodes.BTN_RIGHT,
                        ecodes.BTN_MIDDLE,
                        ecodes.BTN_SIDE,
                        ecodes.BTN_EXTRA,
                    ],
                    ecodes.EV_REL: [ecodes.REL_X, ecodes.REL_Y, ecodes.REL_WHEEL],
                }
                self._mouse = self._create(UInput, caps, "jfremote mouse")
            return self._keyboard if kind == "keyboard" else self._mouse

    @staticmethod
    def _create(uinput, caps, name):
        try:
            return uinput(caps, name=name)
        except (PermissionError, FileNotFoundError, OSError) as err:
            raise VirtualInputError(f"cannot open /dev/uinput: {err}") from err

    @staticmethod
    def _code(name, prefix):
        code = _evdev().ecodes.ecodes.get(name)
        if not name.startswith(prefix) or not isinstance(code, int):
            raise VirtualInputError(f"unknown {prefix.lower()} {name!r}")
        return code

    def press_key(self, spec):
        """Press and release a key, holding the modifiers of a "W-S-KEY_E" style name."""
        ecodes = _evdev().ecodes
        mods, key = parse_key(spec)
        codes = [self._code(name, "KEY_") for name in mods + [key]]
        keyboard = self._device("keyboard")
        for code in codes:
            keyboard.write(ecodes.EV_KEY, code, 1)
        keyboard.syn()
        for code in reversed(codes):
            keyboard.write(ecodes.EV_KEY, code, 0)
        keyboard.syn()

    def click(self, button, action="full"):
        """action: press, release, or full (both)."""
        ecodes = _evdev().ecodes
        if action not in ("press", "release", "full"):
            raise VirtualInputError(f"bad click action {action!r}")
        code = self._code(button, "BTN_")
        mouse = self._device("mouse")
        if action in ("press", "full"):
            mouse.write(ecodes.EV_KEY, code, 1)
            mouse.syn()
        if action in ("release", "full"):
            mouse.write(ecodes.EV_KEY, code, 0)
            mouse.syn()
