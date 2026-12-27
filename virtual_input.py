"""Key presses, and mouse buttons the IPC can't click, through uinput.

jff's IPC can't press keys, and its `click` only does a whole left, right or middle click, so
jfremote creates its own keyboard and mouse. jff sees them like any other device. Needs write
access to /dev/uinput (see the README).
"""

import ctypes
import fcntl
import os
import select
import struct
import threading
import time

import dualsense
from dualsense import DualSense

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

# as many as most games take
MAX_PADS = 4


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
        import evdev.ff
    except ImportError as err:
        raise VirtualInputError("install python-evdev to send keys and clicks") from err
    return evdev


class Vibration:
    """What the games asked the virtual gamepad to play, added up like a pad with two motors does."""

    def __init__(self):
        self._effects = {}  # id -> (strong, weak, ms, 0 for no end)
        self._ends = {}  # id of a playing effect -> when it is over, None for no end

    def upload(self, effect, strong, weak, ms):
        self._effects[effect] = (strong, weak, ms)
        if effect in self._ends:  # a new strength for one that plays
            self.play(effect, 1)

    def erase(self, effect):
        self._effects.pop(effect, None)
        self._ends.pop(effect, None)

    def play(self, effect, count):
        if count <= 0 or effect not in self._effects:
            self._ends.pop(effect, None)
            return
        ms = self._effects[effect][2]
        self._ends[effect] = time.monotonic() + ms * count / 1000 if ms else None

    def now(self):
        """`(strong, weak, seconds)`: the motors, 0 to 65535, and for how long, None for no end."""
        now = time.monotonic()
        for effect in [e for e, end in self._ends.items() if end is not None and end <= now]:
            del self._ends[effect]
        if not self._ends:
            return 0, 0, 0.0
        strong, weak = (
            min(65535, sum(self._effects[effect][motor] for effect in self._ends))
            for motor in (0, 1)
        )
        ends = [end for end in self._ends.values()]
        return strong, weak, None if None in ends else max(ends) - now


# linux/uinput.h and linux/input.h
_EVENT = struct.Struct("@llHHi")
_EV_FF, _EV_UINPUT = 0x15, 0x0101
_UPLOAD, _ERASE = 1, 2
_FF_RUMBLE = 0x50


def _ui_ioctl(number, size, both):
    return (3 if both else 1) << 30 | size << 16 | ord("U") << 8 | number


class VibrationReader(threading.Thread):
    """Answers the games that make the virtual gamepad vibrate, and tells `on_change(strong, weak,
    seconds)`. A game waits for the answer when it uploads an effect, so this runs as long as the pad
    is there. evdev's own `begin_upload` answers only the first of the requests the kernel holds.
    """

    def __init__(self, fd, ff, on_change, ioctl=fcntl.ioctl):
        super().__init__(name="jfremote-rumble", daemon=True)
        self._fd, self._ff, self._on_change, self._ioctl = fd, ff, on_change, ioctl
        self._stop_read, self._stop_write = os.pipe()
        self._vibration = Vibration()

    def run(self):
        try:
            while True:
                ready = select.select([self._fd, self._stop_read], [], [])[0]
                if self._stop_read in ready:
                    return
                try:
                    data = os.read(self._fd, _EVENT.size * 32)
                except BlockingIOError:
                    continue
                if not data:
                    return
                whole = len(data) - len(data) % _EVENT.size
                for _, _, kind, code, value in _EVENT.iter_unpack(data[:whole]):
                    if self._heard(kind, code, value):
                        self._on_change(*self._vibration.now())
        except (OSError, ValueError) as err:
            print(f"rumble: stopped: {err}")
        finally:
            os.close(self._stop_read)

    def stop(self):
        """Ends the thread, before the pad is closed."""
        os.close(self._stop_write)
        if self.is_alive():
            self.join(2)

    def _heard(self, kind, code, value):
        """One event of the kernel. True when the motors may have changed."""
        if kind == _EV_FF:
            if code not in self._vibration._effects:
                return False  # the gain, which is left alone
            self._vibration.play(code, value)
            return True
        if kind != _EV_UINPUT or code not in (_UPLOAD, _ERASE):
            return False
        request = (self._ff.UInputUpload if code == _UPLOAD else self._ff.UInputErase)()
        request.request_id = value
        size = ctypes.sizeof(request)
        begin = 200 if code == _UPLOAD else 202
        try:
            self._ioctl(self._fd, _ui_ioctl(begin, size, True), request)
        except OSError:
            return False  # the game gave up waiting
        request.retval = 0
        if code == _UPLOAD:
            effect = request.effect
            motors = effect.u.ff_rumble_effect
            if effect.type == _FF_RUMBLE:
                self._vibration.upload(
                    effect.id,
                    motors.strong_magnitude,
                    motors.weak_magnitude,
                    effect.ff_replay.length,
                )
        else:
            self._vibration.erase(request.effect_id)
        try:
            self._ioctl(self._fd, _ui_ioctl(begin + 1, size, False), request)
        except OSError:
            pass
        return True


class UinputPad:
    """A plain gamepad that vibrates. `create` is VirtualInput's."""

    def __init__(self, create, on_rumble):
        evdev = _evdev()
        ecodes, AbsInfo = evdev.ecodes, evdev.AbsInfo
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
            ecodes.EV_FF: [ecodes.FF_RUMBLE],
        }
        self._pad = create(evdev.UInput, caps, name="jfremote gamepad")
        self._reader = VibrationReader(self._pad.fd, evdev.ff, on_rumble)
        self._reader.start()

    def button(self, name, pressed):
        ecodes = _evdev().ecodes
        if name not in ecodes.ecodes:
            return  # the touchpad's
        self._pad.write(ecodes.EV_KEY, ecodes.ecodes[name], int(pressed))
        self._pad.syn()

    def state(self, lx, ly, rx, ry, lt, rt, hat_x, hat_y):
        ecodes = _evdev().ecodes
        for axis, value, low, high in (
            (ecodes.ABS_X, lx, -32768, 32767),
            (ecodes.ABS_Y, ly, -32768, 32767),
            (ecodes.ABS_RX, rx, -32768, 32767),
            (ecodes.ABS_RY, ry, -32768, 32767),
            (ecodes.ABS_Z, lt, 0, 255),
            (ecodes.ABS_RZ, rt, 0, 255),
            (ecodes.ABS_HAT0X, hat_x, -1, 1),
            (ecodes.ABS_HAT0Y, hat_y, -1, 1),
        ):
            self._pad.write(ecodes.EV_ABS, axis, max(low, min(high, int(value))))
        self._pad.syn()

    def reset(self):
        ecodes = _evdev().ecodes
        for button in GAMEPAD_BUTTONS:
            self._pad.write(ecodes.EV_KEY, ecodes.ecodes[button], 0)
        self.state(0, 0, 0, 0, 0, 0, 0, 0)

    def close(self):
        self._reader.stop()
        VirtualInput._close(self._pad)


class VirtualInput:
    def __init__(self):
        self.on_rumble = lambda player, strong, weak, seconds: None  # called on a thread
        self._lock = threading.Lock()
        self._keyboard = None
        self._mouse = None
        self._pads = {}  # player -> UinputPad or DualSense

    def _device(self, kind):
        evdev = _evdev()
        UInput, ecodes = evdev.UInput, evdev.ecodes
        with self._lock:
            if kind == "keyboard" and self._keyboard is None:
                keys = [code for code in ecodes.keys if code < ecodes.BTN_MISC]
                self._keyboard = self._create(
                    UInput, {ecodes.EV_KEY: keys}, name="jfremote keyboard"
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
                self._mouse = self._create(UInput, caps, name="jfremote mouse")
            return {
                "keyboard": self._keyboard,
                "mouse": self._mouse,
            }[kind]

    def _pad(self, player, dualsense=None):
        """The gamepad of a player, from 0. A game sees one more controller from their first press on.
        `dualsense`: whether it has to be one, the other kind is replaced. None: as it is."""
        if player not in range(MAX_PADS):
            raise VirtualInputError(f"no gamepad {player!r}")
        there = self._pads.get(player)
        if dualsense and not isinstance(there, DualSense) and not self.dualsense_supported():
            dualsense = False
        if there is not None and dualsense not in (None, isinstance(there, DualSense)):
            self.gamepad_close(player)
        with self._lock:
            if player not in self._pads:

                def rumble(*motors):
                    self.on_rumble(player, *motors)

                self._pads[player] = (
                    self._create(DualSense, player, rumble)
                    if dualsense
                    else UinputPad(self._create, rumble)
                )
            return self._pads[player]

    @staticmethod
    def _create(kind, *args, **named):
        try:
            return kind(*args, **named)
        except OSError as err:
            raise VirtualInputError(f"cannot make a virtual {kind.__name__}: {err}") from err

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

    def key(self, name, down):
        """Hold a key, or let go of it."""
        ecodes = _evdev().ecodes
        code = self._code(name, "KEY_")
        keyboard = self._device("keyboard")
        keyboard.write(ecodes.EV_KEY, code, 1 if down else 0)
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

    dualsense_supported = staticmethod(dualsense.supported)

    def gamepad_plug(self, dualsense, player=0):
        """The controller a player has now. With `dualsense` games get its motion and its touchpad."""
        self._pad(player, bool(dualsense))

    def gamepad_button(self, button, pressed, player=0):
        """Press (1) or release (0) a gamepad button."""
        if button != "TOUCHPAD" and button not in GAMEPAD_BUTTONS:
            raise VirtualInputError(f"unknown gamepad button {button!r}")
        self._pad(player).button(button, bool(pressed))

    def gamepad_state(self, lx, ly, rx, ry, lt, rt, hat_x, hat_y, player=0):
        """Update all analog sticks, triggers, and D-pad hat in one sync."""
        self._pad(player).state(lx, ly, rx, ry, lt, rt, hat_x, hat_y)

    def gamepad_motion(self, phone_us, gyro, accel, player=0):
        """See DualSense.motion. The other kind of gamepad has none."""
        pad = self._pad(player, True)
        if isinstance(pad, DualSense):
            pad.motion(phone_us, gyro, accel)

    def gamepad_touch(self, finger, down, x, y, player=0):
        """See DualSense.touch."""
        if finger not in (0, 1):
            raise VirtualInputError(f"no finger {finger!r}")
        pad = self._pad(player, True)
        if isinstance(pad, DualSense):
            pad.touch(finger, down, x, y)

    def close(self):
        """Destroy the virtual devices, so a stopped jfremote leaves no pad behind."""
        with self._lock:
            devices = (self._keyboard, self._mouse)
            self._keyboard = self._mouse = None
        for player in list(self._pads):
            self.gamepad_close(player)
        for device in devices:
            if device is not None:
                self._close(device)

    @staticmethod
    def _close(device):
        try:
            device.close()
        except OSError:
            pass

    def gamepad_close(self, player):
        """Takes a player's gamepad away, as if its cable was pulled."""
        with self._lock:
            pad = self._pads.pop(player, None)
        if pad is not None:
            pad.close()

    def gamepads(self):
        """The players that have a gamepad now."""
        return list(self._pads)

    def gamepad_reset(self, player=0):
        """Release all buttons and center all axes of a gamepad (safe if never opened)."""
        pad = self._pads.get(player)
        if pad is not None:
            pad.reset()
