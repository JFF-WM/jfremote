"""A virtual PlayStation 5 controller, through uhid: the one way games on Linux get gyro and touchpad.

The kernel's hid-playstation driver takes it for a real one on Bluetooth, and so do Steam, SDL and
Proton, which read it themselves. Needs write access to /dev/uhid (see the README).
"""

import os
import select
import struct
import threading
import time
import zlib

DEVICE = "/dev/uhid"
NAME = "DualSense Wireless Controller"
IDLE_S = 0.1  # how often the state is said again: a controller that says nothing seems gone
TOUCHPAD = 1920, 1080

# linux/uhid.h
_DESTROY, _START, _OUTPUT, _GET_REPORT, _GET_REPORT_REPLY = 1, 2, 6, 9, 10
_CREATE2, _INPUT2, _SET_REPORT, _SET_REPORT_REPLY = 11, 12, 13, 14
_EVENT_SIZE = 4380
_BUS_BLUETOOTH = 5

# what the controller says about itself: its report descriptor, and the date of its firmware
_DESCRIPTOR = bytes.fromhex(
    "05010905a10185010930093109320935150026ff007508950481020939150025073500463b01651475049501"
    "8142650005091901290e150025017501950e8102750695018101050109330934150026ff0075089502810206"
    "00ff150026ff007508954d853109319102093b810285320932958d91028533093395cd910285340934960d01"
    "910285350935964d01910285360936968d0191028537093796cd01910285380938960d029102853909399622"
    "0291020680ff850509339528b10285080934952fb102850909249513b10285200926953fb10285220940953f"
    "b10285800928953fb10285810929953fb1028582092a9509b1028583092b953fb10285f10931953fb10285f2"
    "0932950fb10285f00930953fb102c0"
)
_FIRMWARE = bytes.fromhex(
    "204a756e203139203230323331343a34373a3334030044000802000136000001c1c800000000000000000000"
    "54010000140000000b0001000600000000000000"
)
# after the address
_PAIRING = bytes.fromhex("0825001e00ee74d0bc00000000")

# with these a unit of the gyro is 1/20 degree a second, one of the accelerometer 1/10000 g
_GYRO_UNITS, _ACCEL_UNITS = 20, 10000 / 9.80665
_CALIBRATION = struct.pack(
    "<B17h6x",
    *(0x05, 0, 0, 0),
    *(10000, -10000) * 3,
    *(500, 500),
    *(10000, -10000) * 3,
)

# where a button is: the byte of the report and its bit
_BUTTONS = {
    "BTN_WEST": (0, 0x10),
    "BTN_SOUTH": (0, 0x20),
    "BTN_EAST": (0, 0x40),
    "BTN_NORTH": (0, 0x80),
    "BTN_TL": (1, 0x01),
    "BTN_TR": (1, 0x02),
    "BTN_SELECT": (1, 0x10),
    "BTN_START": (1, 0x20),
    "BTN_THUMBL": (1, 0x40),
    "BTN_THUMBR": (1, 0x80),
    "BTN_MODE": (2, 0x01),
    "TOUCHPAD": (2, 0x02),
}
# clockwise from up, 8 for the middle
_HAT = {(0, -1): 0, (1, -1): 1, (1, 0): 2, (1, 1): 3, (0, 1): 4, (-1, 1): 5, (-1, 0): 6, (-1, -1): 7}


def _signed(kind, report):
    """A Bluetooth report ends with a checksum that begins with what kind it is."""
    return report + struct.pack("<I", zlib.crc32(report, zlib.crc32(bytes([kind]))))


def _short(value):
    return max(-32768, min(32767, round(value)))


def supported():
    return os.access(DEVICE, os.R_OK | os.W_OK)


class DualSense(threading.Thread):
    """`on_rumble(strong, weak, seconds)` is called on this thread, like a VibrationReader's."""

    def __init__(self, player, on_rumble):
        super().__init__(name="jfremote-dualsense", daemon=True)
        self._on_rumble = on_rumble
        self._lock = threading.Lock()
        self._number = 0
        self._clock = 0.0  # seconds, the phone's while the controller moves
        self._moved_at = 0.0
        self._phone_us = None
        self._touches = 0
        self._running = False
        self._rest()
        # its own for each player, the driver refuses a second one with the same
        self._address = bytes([0x02, 0x6A, 0x66, 0x72, 0x00, player])
        self._fd = os.open(DEVICE, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        self._stop_read, self._stop_write = os.pipe()
        uniq = ":".join(f"{part:02x}" for part in self._address)
        ids = (len(_DESCRIPTOR), _BUS_BLUETOOTH, 0x054C, 0x0CE6, 0x0100, 0)
        create = struct.pack("=I128s64s64sHHIIII", _CREATE2, NAME.encode(), b"jfremote", uniq.encode(), *ids)
        try:
            os.write(self._fd, create + _DESCRIPTOR)
        except OSError:
            for fd in (self._fd, self._stop_read, self._stop_write):
                os.close(fd)
            raise
        self.start()

    def _rest(self):
        self._held = [0, 0, 0]
        self._axes = (0, 0, 0, 0, 0, 0, 0, 0)
        self._gyro = (0, 0, 0)
        self._accel = (0, _short(9.80665 * _ACCEL_UNITS), 0)  # lying on a table
        self._fingers = [bytes([0x80, 0, 0, 0])] * 2  # nobody
        self._used = False

    def button(self, name, pressed):
        byte, bit = _BUTTONS[name]
        with self._lock:
            self._held[byte] = self._held[byte] | bit if pressed else self._held[byte] & ~bit
            self._send()

    def state(self, *axes):
        """Sticks from -32768 to 32767, triggers from 0 to 255, the D-pad -1, 0 or 1."""
        with self._lock:
            self._axes = tuple(int(value) for value in axes)
            self._send()

    def motion(self, phone_us, gyro, accel):
        """Degrees a second and m/s2, x to the right, y up, z to the player."""
        with self._lock:
            # what the phone measured between two, however the network delivers them
            if self._phone_us is not None and 0 < phone_us - self._phone_us < 1e5:
                self._clock += (phone_us - self._phone_us) / 1e6
            else:
                self._clock += 0.005
            self._phone_us = phone_us
            self._moved_at = time.monotonic()
            self._gyro = tuple(_short(value * _GYRO_UNITS) for value in gyro)
            self._accel = tuple(_short(value * _ACCEL_UNITS) for value in accel)
            self._send()

    def touch(self, finger, down, x, y):
        """One of two fingers on the touchpad, from 0 to 1 both ways."""
        with self._lock:
            before = self._fingers[finger]
            if not down:
                self._fingers[finger] = bytes([before[0] | 0x80]) + before[1:]
            else:
                if before[0] & 0x80:
                    self._touches = (self._touches + 1) % 0x80
                    number = self._touches
                else:
                    number = before[0]
                x, y = (min(size - 1, int(max(0.0, at) * size)) for at, size in zip((x, y), TOUCHPAD))
                self._fingers[finger] = bytes([number]) + (y << 12 | x).to_bytes(3, "little")
            self._send()

    def reset(self):
        with self._lock:
            self._rest()
            self._send()
            self._used = False

    def _send(self):
        self._used = True
        if not self._running:
            return  # said when the driver is ready
        lx, ly, rx, ry, lt, rt, hat_x, hat_y = self._axes
        sticks = [max(0, min(255, (value + 32768) >> 8)) for value in (lx, ly, rx, ry)]
        triggers = [max(0, min(255, value)) for value in (lt, rt)]
        way = lambda value: (value > 0) - (value < 0)  # noqa: E731
        hat = _HAT.get((way(hat_x), way(hat_y)), 8)
        pulled = (0x04 if lt > 0 else 0) | (0x08 if rt > 0 else 0)
        self._number = (self._number + 1) % 256
        state = struct.pack(
            "<7B4B4x6hIx4s4s12x3B8x",
            *(*sticks, *triggers, self._number),
            *(self._held[0] | hat, self._held[1] | pulled, self._held[2], 0),
            *(*self._gyro, *self._accel),
            int(self._clock * 3e6) & 0xFFFFFFFF,
            *self._fingers,
            *(0x2A, 0, 0),  # a full battery
        )
        report = _signed(0xA1, b"\x31\x00" + state + bytes(9))
        try:
            os.write(self._fd, struct.pack("=IH", _INPUT2, len(report)) + report)
        except OSError:
            pass  # the next one says it all again

    def run(self):
        said = time.monotonic()
        try:
            while True:
                ready = select.select([self._fd, self._stop_read], [], [], IDLE_S if self._used else 1)[0]
                if self._stop_read in ready:
                    return
                if self._fd in ready:
                    try:
                        self._heard(os.read(self._fd, _EVENT_SIZE))
                    except BlockingIOError:
                        pass
                now = time.monotonic()
                if now - said >= IDLE_S:
                    self._idle(now, now - said)
                    said = now
        except OSError as err:
            print(f"dualsense: stopped: {err}")

    def _idle(self, now, passed):
        with self._lock:
            if not self._used:
                return
            if now - self._moved_at > IDLE_S:  # no news of it is no turning
                self._gyro = (0, 0, 0)
                self._phone_us = None
                self._clock += min(passed, 1.0)
            self._send()

    def _heard(self, event):
        kind = struct.unpack_from("=I", event)[0]
        if kind == _START:
            with self._lock:
                self._running = True
                self._send()
        elif kind == _GET_REPORT:
            request, number = struct.unpack_from("=IB", event, 4)
            report = self._feature(number)
            answer = struct.pack("=IIHH", _GET_REPORT_REPLY, request, 0 if report else 22, len(report))
            os.write(self._fd, answer + report)
        elif kind == _SET_REPORT:
            os.write(self._fd, struct.pack("=IIH", _SET_REPORT_REPLY, struct.unpack_from("=I", event, 4)[0], 0))
        elif kind == _OUTPUT:
            size = struct.unpack_from("=H", event, 4 + 4096)[0]
            motors = asked_motors(event[4 : 4 + size])
            if motors is not None:
                self._on_rumble(*motors, None if any(motors) else 0.0)

    def _feature(self, number):
        """What the driver and Steam ask for once. Empty for what nobody needs."""
        report = {
            0x05: _CALIBRATION[:-4],
            0x09: b"\x09" + self._address[::-1] + _PAIRING[:-4],
            0x20: _FIRMWARE[:-4],
        }.get(number)
        return _signed(0xA3, report) if report else b""

    def close(self):
        os.close(self._stop_write)
        if self.is_alive() and threading.current_thread() is not self:
            self.join(2)
        with self._lock:
            try:
                os.write(self._fd, struct.pack("=I", _DESTROY))
            except OSError:
                pass
            os.close(self._fd)
        os.close(self._stop_read)


def asked_motors(report):
    """`(strong, weak)` from 0 to 65535 that an output report asks for, None when it is about the lights."""
    if len(report) < 48 or report[0] != 0x31:
        return None
    # programs put a flag in the second byte, the driver has a third before the rest
    common = report[2:] if report[1] & 0x02 else report[3:]
    flags = common[0], common[1], common[38]
    if flags[0] & 0x01 or flags[2] & 0x04:
        return common[3] * 257, common[2] * 257
    return None if any(flags) else (0, 0)
