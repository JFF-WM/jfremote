"""Bluetooth for jfremote: a phone can reach the server over a Bluetooth link instead of the network.

The link is only a pipe. jfremote registers a Bluetooth serial service (RFCOMM, `SERVICE_UUID`) with
BlueZ; every connection a phone makes to it is piped, byte for byte, to jfremote's own HTTPS port.
TLS, the pinned certificate, the pairing code and the tokens all run through it unchanged, so
Bluetooth adds a way in and takes no protection away.

The phone has to be paired with the PC in the operating systems' Bluetooth settings first: the
service asks BlueZ for an authenticated link, so a device that is not paired cannot connect.

Every phone gets an address of its own in 127.77.0.0/16 as the source of its connection, so the
failed-attempt lockout of one phone does not lock out the others (see `source_ip`). Only a program
running on this PC can use such an address: the network never delivers one.
"""

import hashlib
import ipaddress
import os
import select
import socket
import subprocess
import threading

# This project's own service UUID: the jfconnect app looks the PC up by it.
SERVICE_UUID = "4a8f1c52-6b0e-4d3a-9c57-2e1d7a0b9f36"
PROFILE_PATH = "/org/jfremote/bluetooth"
# The RFCOMM channel (1-30) the service listens on; the phone finds it through SDP.
RFCOMM_CHANNEL = 22

# Where the connections of Bluetooth phones come from, as far as the server can tell.
SOURCE_NET = ipaddress.ip_network("127.77.0.0/16")

MAX_LINKS = 16  # at the same time; a phone uses a few (control, windows, requests)
CHUNK = 64 * 1024

PROFILE_XML = """
<node>
  <interface name="org.bluez.Profile1">
    <method name="Release"/>
    <method name="NewConnection">
      <arg type="o" name="device" direction="in"/>
      <arg type="h" name="fd" direction="in"/>
      <arg type="a{sv}" name="fd_properties" direction="in"/>
    </method>
    <method name="RequestDisconnection">
      <arg type="o" name="device" direction="in"/>
    </method>
  </interface>
</node>
"""


def source_ip(device_path):
    """The loopback address one phone's connections come from, the same one every time.

    `device_path` is BlueZ's name for the phone (/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF).
    """
    digest = hashlib.sha256(str(device_path).encode()).digest()
    return f"127.77.{digest[0]}.{digest[1] or 1}"


def in_bluetooth_range(ip):
    """Whether `ip` is one of the addresses `source_ip` gives."""
    try:
        return ipaddress.ip_address(ip) in SOURCE_NET
    except ValueError:
        return False


def adapter_address():
    """The Bluetooth address of this PC's adapter (it goes into the pairing QR), or "" if unknown."""
    try:
        out = subprocess.run(
            ["bluetoothctl", "show"], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "Controller" and len(parts[1]) == 17:
            return parts[1].upper()
    return ""


class BluetoothService:
    """Registers the service with BlueZ and pipes every connection to the HTTPS server.

    `host`/`port` are where the server listens. `log` takes one line.
    """

    def __init__(self, host, port, log=print):
        # the server may listen on one address only; a wildcard is reached through loopback
        self._loopback = host in ("0.0.0.0", "", "127.0.0.1", "localhost")
        self._host = "127.0.0.1" if self._loopback else host
        self._port = port
        self._log = log
        self._links = threading.BoundedSemaphore(MAX_LINKS)
        self._active_lock = threading.Lock()
        self.active_links = 0
        self.max_links = MAX_LINKS
        self.registered = False

    def start(self):
        """Register in the background; BlueZ being absent is logged, not fatal."""
        threading.Thread(target=self._run, name="jfremote-bluetooth", daemon=True).start()

    # --- BlueZ ---------------------------------------------------------------------------------

    def _run(self):
        try:
            from gi.repository import Gio, GLib
        except ImportError as e:
            self._log(f"bluetooth: PyGObject is needed ({e})")
            return
        # a main loop of our own: nothing else in jfremote iterates GLib's default one
        context = GLib.MainContext.new()
        context.push_thread_default()
        loop = GLib.MainLoop(context)
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            node = Gio.DBusNodeInfo.new_for_xml(PROFILE_XML)
            bus.register_object(PROFILE_PATH, node.interfaces[0], self._on_call, None, None)
            options = {
                "Name": GLib.Variant("s", "jfremote"),
                "Role": GLib.Variant("s", "server"),
                # without a channel BlueZ publishes a record with no RFCOMM entry: nothing to connect to
                "Channel": GLib.Variant("q", RFCOMM_CHANNEL),
                # only a phone that is paired with this PC may connect
                "RequireAuthentication": GLib.Variant("b", True),
                # no "allow this device?" question for a device that is paired already
                "RequireAuthorization": GLib.Variant("b", False),
            }
            bus.call_sync(
                "org.bluez",
                "/org/bluez",
                "org.bluez.ProfileManager1",
                "RegisterProfile",
                GLib.Variant("(osa{sv})", (PROFILE_PATH, SERVICE_UUID, options)),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
        except GLib.Error as e:
            self._log(f"bluetooth: could not register with BlueZ ({e.message}): is bluetoothd running?")
            return
        self.registered = True
        self._log(f"bluetooth: waiting for phones (service {SERVICE_UUID})")
        loop.run()

    def _on_call(self, connection, sender, path, interface, method, params, invocation):
        if method != "NewConnection":  # Release, RequestDisconnection
            invocation.return_value(None)
            return
        try:
            device, index, _properties = params.unpack()
            fd = invocation.get_message().get_unix_fd_list().get(index)
        except Exception as e:
            self._log(f"bluetooth: a connection arrived but BlueZ's file descriptor could not be read: {e}")
            invocation.return_dbus_error("org.bluez.Error.Rejected", f"no file descriptor: {e}")
            return
        self._log(f"bluetooth: {device} connected")
        invocation.return_value(None)
        threading.Thread(
            target=self.link, args=(fd, device), name="jfremote-bluetooth-link", daemon=True
        ).start()

    # --- one link ------------------------------------------------------------------------------

    def link(self, fd, device):
        """Pipes the Bluetooth connection `fd` (closed here) to the server until either end closes."""
        if not self._links.acquire(blocking=False):
            self._log(f"bluetooth: {device}: too many links, refused")
            os.close(fd)
            return
        with self._active_lock:
            self.active_links += 1
        source = (source_ip(device), 0) if self._loopback else None
        try:
            try:
                tcp = socket.create_connection((self._host, self._port), timeout=5, source_address=source)
            except OSError as e:
                self._log(f"bluetooth: {device}: the server did not answer: {e}")
                return
            with tcp:
                tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                tcp.settimeout(None)
                self._pipe(fd, tcp)
            self._log(f"bluetooth: {device} closed")
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            with self._active_lock:
                self.active_links = max(0, self.active_links - 1)
            self._links.release()

    @staticmethod
    def _pipe(fd, tcp):
        while True:
            try:
                ready, _, _ = select.select([fd, tcp], [], [])
                if tcp in ready:
                    data = tcp.recv(CHUNK)
                    if not data:
                        return
                    view = memoryview(data)
                    while view:
                        view = view[os.write(fd, view) :]
                if fd in ready:
                    data = os.read(fd, CHUNK)
                    if not data:
                        return
                    tcp.sendall(data)
            except OSError:  # one end went away
                return
