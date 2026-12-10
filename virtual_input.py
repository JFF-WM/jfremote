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


GAMEPAD_BUTTONS = (
    "BTN_SOUTH",
    "BTN_EAST",
    "BTN_WEST",
    "BTN_NORTH",
    "BTN_TL",
    "BTN_TR",
    "BTN_SELECT",
    "BTN_START",
    "BTN_MODE",
    "BTN_THUMBL",
    "BTN_THUMBR",
)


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
        self._gamepad = None

    def _device(self, kind):
        evdev = _evdev()
        UInput, ecodes, AbsInfo = evdev.UInput, evdev.ecodes, evdev.AbsInfo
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
            if kind == "gamepad" and self._gamepad is None:
                stick = AbsInfo(
                    value=0, min=-32768, max=32767, fuzz=16, flat=128, resolution=0
                )
                trigger = AbsInfo(value=0, min=0, max=255, fuzz=0, flat=0, resolution=0)
                hat = AbsInfo(value=0, min=-1, max=1, fuzz=0, flat=0, resolution=0)
                caps = {
                    ecodes.EV_KEY: [ecodes.ecodes[b] for b in GAMEPAD_BUTTONS],
                    ecodes.EV_ABS: [
                        (ecodes.ABS_X, stick),
                        (ecodes.ABS_Y, stick),
                        (ecodes.ABS_RX, stick),
                        (ecodes.ABS_RY, stick),
                        (ecodes.ABS_Z, trigger),
                        (ecodes.ABS_RZ, trigger),
                        (ecodes.ABS_HAT0X, hat),
                        (ecodes.ABS_HAT0Y, hat),
                    ],
                }
                self._gamepad = self._create(UInput, caps, "jfremote gamepad")
            return {
                "keyboard": self._keyboard,
                "mouse": self._mouse,
                "gamepad": self._gamepad,
            }[kind]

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

    def mouse_move(self, dx, dy):
        """Relative motion from a real (virtual) mouse: a game that locks the pointer gets it as camera movement."""
        ecodes = _evdev().ecodes
        mouse = self._device("mouse")
        dx, dy = int(dx), int(dy)
        if dx:
            mouse.write(ecodes.EV_REL, ecodes.REL_X, dx)
        if dy:
            mouse.write(ecodes.EV_REL, ecodes.REL_Y, dy)
        if dx or dy:
            mouse.syn()

    def gamepad_button(self, button, pressed):
        """Press (1) or release (0) a gamepad button."""
        if button not in GAMEPAD_BUTTONS:
            raise VirtualInputError(f"unknown gamepad button {button!r}")
        ecodes = _evdev().ecodes
        pad = self._device("gamepad")
        pad.write(ecodes.EV_KEY, ecodes.ecodes[button], 1 if pressed else 0)
        pad.syn()

    def gamepad_state(self, lx, ly, rx, ry, lt, rt, hat_x, hat_y):
        """Update all analog sticks, triggers, and D-pad hat in one sync."""
        ecodes = _evdev().ecodes
        pad = self._device("gamepad")
        pad.write(ecodes.EV_ABS, ecodes.ABS_X, max(-32768, min(32767, int(lx))))
        pad.write(ecodes.EV_ABS, ecodes.ABS_Y, max(-32768, min(32767, int(ly))))
        pad.write(ecodes.EV_ABS, ecodes.ABS_RX, max(-32768, min(32767, int(rx))))
        pad.write(ecodes.EV_ABS, ecodes.ABS_RY, max(-32768, min(32767, int(ry))))
        pad.write(ecodes.EV_ABS, ecodes.ABS_Z, max(0, min(255, int(lt))))
        pad.write(ecodes.EV_ABS, ecodes.ABS_RZ, max(0, min(255, int(rt))))
        pad.write(ecodes.EV_ABS, ecodes.ABS_HAT0X, max(-1, min(1, int(hat_x))))
        pad.write(ecodes.EV_ABS, ecodes.ABS_HAT0Y, max(-1, min(1, int(hat_y))))
        pad.syn()

    def close(self):
        """Destroy the virtual devices, so a stopped jfremote leaves no pad behind."""
        with self._lock:
            devices = (self._keyboard, self._mouse, self._gamepad)
            self._keyboard = self._mouse = self._gamepad = None
        for device in devices:
            if device is not None:
                try:
                    device.close()
                except OSError:
                    pass

    def gamepad_reset(self):
        """Release all gamepad buttons and center all axes (safe if never opened)."""
        if self._gamepad is None:
            return
        ecodes = _evdev().ecodes
        pad = self._gamepad
        for b in GAMEPAD_BUTTONS:
            pad.write(ecodes.EV_KEY, ecodes.ecodes[b], 0)
        for axis in (
            ecodes.ABS_X,
            ecodes.ABS_Y,
            ecodes.ABS_RX,
            ecodes.ABS_RY,
            ecodes.ABS_Z,
            ecodes.ABS_RZ,
            ecodes.ABS_HAT0X,
            ecodes.ABS_HAT0Y,
        ):
            pad.write(ecodes.EV_ABS, axis, 0)
        pad.syn()
