"""Security for jfremote: a pinned self-signed certificate, paired devices and the limits around them.

Kept apart from jfremote.py (no Quart, no GTK, no jff) so the `pair`, `devices`, `revoke`,
`access` and `outputs` commands start fast and without touching uinput.

State lives in ~/.local/share/jfremote (JFREMOTE_STATE_DIR overrides it), mode 0700:

  cert.pem, key.pem   the server's self-signed certificate; the phone pins its SHA-256 fingerprint
  devices.json        one entry per paired phone: only a hash of its token, never the token
  pairing.json        the pairing that `jfremote pair` has open right now (a hash of its code)
  auth.log            failed attempts, pairings and revocations
  admin.json          the running server's admin page link, for `jfremote admin` (see jfremote_admin.py)
"""

import argparse
import datetime
import fcntl
import fnmatch
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

DEFAULT_PORT = 5000

VIEW = "view"  # the window list and thumbnails
CONTROL = "control"  # pointer, keys, scripts, uploads, everything else (includes view)
PERMISSIONS = (VIEW, CONTROL)

# The menu is the app's Menu screen: the applications, games and Steam lists, the commands (scripts),
# monitors and the cards of menu.json, with the links they open. It is off for every phone until
# someone allows it (admin page, jfshell panel or `jfremote.py menu`), on top of view/control.
MENU_ROUTES = ("/api/menu", "/api/apps", "/api/steam", "/scripts", "/launch_app")
MENU_ROUTE_PREFIXES = (
    "/api/monitors",  # also /api/monitors/<name>/<op>
    "/api/games",  # and their covers
    "/ws/play",
    "/ws/screen",
)
# websocket commands of /ws. get_clipboard is here because it hands the PC's clipboard (often a
# password or a token) to the phone and only the Clipboard card of the menu uses it. set_clipboard
# is not: the viewer, share and voice input send text through it.
MENU_COMMANDS = frozenset(
    {"execute_script", "open_steam_game", "open_url", "open_custom_url", "get_clipboard"}
)

# a browser keeps its token here: a page cannot put it in a header of a websocket. The prefix ties it
# to this host over https, and no script can read it
COOKIE = "__Host-jfremote"
COOKIE_SECONDS = 400 * 24 * 3600
# what can be typed: no letters that look like digits
CODE_LETTERS = "23456789ABCDEFGHJKMNPQRSTVWXYZ"

PAIR_SECONDS = 300  # how long a pairing code lives
PAIR_MAX_WRONG_CODES = 3  # wrong codes before the open pairing is closed
FAIL_LIMIT = 5  # failed attempts from one address ...
FAIL_WINDOW = 60  # ... within this many seconds lock that address out ...
LOCKOUT_SECONDS = 300  # ... for this long
WATCH_NOTICE_INTERVAL = (
    300  # one "is watching" notification per device per this many seconds
)
RELOAD_INTERVAL = 1.0  # how often devices.json is checked for a change made by the CLI
LAST_SEEN_FLUSH = 30  # last-seen times are written to disk at most this often
MAX_STREAMS = 2  # game or audio streams of one kind a device may have open (a reconnect overlaps its predecessor)

NAME_MAX = 40


# --- where things are kept -----------------------------------------------------------------------


def state_dir():
    path = Path(
        os.environ.get("JFREMOTE_STATE_DIR") or "~/.local/share/jfremote"
    ).expanduser()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def load_ini(paths):
    """The first config.ini that can be read, as a dict ({} when there is none)."""
    for file_path in paths:
        try:
            with open(os.path.expanduser(file_path), "rb") as f:
                return tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            continue
    return {}


def parse_private_apps(value):
    """`private_apps` from the ini: a list (or one string) of app ids, matched case-insensitively with * and ?."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip().lower() for v in value if str(v).strip()]


def is_private(app_id, patterns):
    app_id = (app_id or "").lower()
    return bool(app_id) and any(fnmatch.fnmatchcase(app_id, p) for p in patterns)


def normalize_outputs(outputs):
    """Clean, deduplicated list of output names (supports exact names and wildcards like TRANSIENT*)."""
    if outputs is None:
        return []
    if isinstance(outputs, str):
        outputs = [outputs]
    if not isinstance(outputs, (list, tuple, set)):
        raise ValueError("outputs must be a list of output names")
    cleaned = []
    for item in outputs:
        name = str(item or "").strip()
        if not name or len(name) > 64 or any(c.isspace() or ord(c) < 32 for c in name):
            raise ValueError(f"invalid output name: {item!r}")
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


def output_allowed(device, output_name):
    """True only when output_name matches one of the device's manually allowed outputs."""
    if not device or not output_name:
        return False
    allowed = device.get("allowed_outputs") or []
    target = str(output_name).strip()
    return any(fnmatch.fnmatchcase(target, pattern) for pattern in allowed)


def interface_addresses():
    """[(interface, ipv4)] of this PC, loopback left out."""
    found = []
    try:
        import netifaces

        for name in netifaces.interfaces():
            for link in netifaces.ifaddresses(name).get(netifaces.AF_INET, []):
                ip = link.get("addr", "")
                if ip and not ip.startswith("127."):
                    found.append((name, ip))
    except ImportError:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with probe:
                probe.connect(("192.0.2.1", 9))  # no packet is sent
                found.append(("default", probe.getsockname()[0]))
        except OSError:
            pass
    return found


def own_networks():
    """[{"name": "wlan0", "network": "192.168.1.0/24"}] this PC is in, the ones of containers and VPNs left out."""
    try:
        import netifaces
    except ImportError:
        return []
    found = []
    for name in netifaces.interfaces():
        if name.startswith(("docker", "br-", "virbr", "veth")) or any(
            bad in name.lower() for bad in ("tun", "tap", "vpn")
        ):
            continue
        for link in netifaces.ifaddresses(name).get(netifaces.AF_INET, []):
            mask = link.get("netmask") or link.get("mask") or "255.255.255.0"
            networks = parse_networks(f"{link.get('addr')}/{str(mask).split('/')[-1]}")
            if networks and not networks[0].startswith("127."):
                found.append({"name": name, "network": networks[0]})
    return found


def parse_networks(value):
    """Networks (`192.168.1.0/24`) or single addresses, one or a list, as the networks they stand for.

    What cannot be read is left out: a mistake lets nobody in. So is a network of every address.
    """
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    found = []
    for word in value:
        try:
            network = ipaddress.ip_network(str(word).strip(), strict=False)
        except ValueError:
            continue
        if network.prefixlen and str(network) not in found:
            found.append(str(network))
    return found


def networks_path():
    return state_dir() / "networks.json"


def allowed_networks(ini):
    """The networks phones may connect from: those chosen in the panel, else the ini's `local_network_range`."""
    try:
        return parse_networks(json.loads(networks_path().read_text())["networks"])
    except (OSError, ValueError, KeyError, TypeError):
        return parse_networks(ini.get("local_network_range"))


def save_networks(networks):
    _write_private(networks_path(), json.dumps({"networks": networks}).encode())


def in_networks(ip, networks):
    try:
        address = ipaddress.ip_address(ip)
    except (TypeError, ValueError):
        return False
    return any(address in ipaddress.ip_network(network) for network in networks)


def resolve_bind(value):
    """`bind_address` from the ini: an IP, or the name of an interface (eth0, wlan0). Empty: all of them."""
    value = str(value or "").strip()
    if not value:
        return "0.0.0.0"
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    for name, ip in interface_addresses():
        if name == value:
            return ip
    # an address that cannot be found must stop the server, not quietly open it to every interface
    raise SystemExit(
        f"bind_address = {value!r} is neither an IP address nor a network interface of this PC"
    )


# --- the certificate -----------------------------------------------------------------------------


def _write_private(path, data):
    tmp = Path(f"{path}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _make_certificate(cert_path, key_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "jfremote")])
    names = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    host = socket.gethostname()
    if host:
        names.append(x509.DNSName(host))
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    _write_private(
        key_path,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    _write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))


def fingerprint(cert_path):
    """SHA-256 of the certificate (DER), lowercase hex: what the phone pins."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_pem_x509_certificate(Path(cert_path).read_bytes())
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def ensure_certificate(directory=None):
    """(cert path, key path, fingerprint); the certificate is made on the first run."""
    directory = Path(directory) if directory else state_dir()
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    if not (cert_path.exists() and key_path.exists()):
        _make_certificate(cert_path, key_path)
        print(f"Made the server certificate in {directory}")
    return cert_path, key_path, fingerprint(cert_path)


# --- the log, notifications ----------------------------------------------------------------------

_logger = None


def _printable(value, limit=200):
    return re.sub(r"[^\x20-\x7e]", "?", str(value))[:limit]


def log_event(message):
    """One line on the screen and in auth.log (what is logged from the network is made printable first)."""
    global _logger
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
    print(f"[security] {line}")
    try:
        if _logger is None:
            path = state_dir() / "auth.log"
            _logger = logging.getLogger("jfremote.security")
            _logger.setLevel(logging.INFO)
            _logger.propagate = False
            handler = logging.handlers.RotatingFileHandler(
                path, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
            )
            _logger.addHandler(handler)
            os.chmod(path, 0o600)
        _logger.info(line)
    except OSError as e:
        print(f"[security] could not write auth.log: {e}")


def notify(title, body):
    """A desktop notification through notify-send; silently nothing when it is not installed."""
    exe = shutil.which("notify-send")
    if not exe:
        return

    def run():
        try:
            subprocess.run(
                [exe, "--app-name=jfremote", "--", title, html.escape(body)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    threading.Thread(target=run, daemon=True).start()


_watch_noticed = {}


def notify_watching(device):
    """ "<phone> is watching your windows", at most once in a while for each device."""
    now = time.monotonic()
    last = _watch_noticed.get(device["id"])
    if last is not None and now - last < WATCH_NOTICE_INTERVAL:
        return
    _watch_noticed[device["id"]] = now
    log_event(f"watching device={_printable(device['name'])} id={device['id']}")
    notify("jfremote", f"{device['name']} is watching your windows")


# --- devices -------------------------------------------------------------------------------------


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def clean_name(name):
    """A device name from the network made safe to show and log."""
    name = re.sub(r"[\x00-\x1f\x7f]", " ", name) if isinstance(name, str) else ""
    name = " ".join(name.split())[:NAME_MAX]
    return name or "phone"


class PairingClosed(Exception):
    """Nobody ran `jfremote pair`, or its time is over."""


class PairingRejected(Exception):
    """The code is wrong."""


class PairingSetupError(Exception):
    """A pairing cannot be opened: this PC's address is not known."""


def menu_allowed(device):
    """True only when the device was explicitly given the menu (a missing key means no)."""
    return bool(device) and device.get("menu") is True


def needs_menu(path):
    """True for the HTTP routes that belong to the menu."""
    return path in MENU_ROUTES or any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in MENU_ROUTE_PREFIXES
    )


class DeviceStore:
    """devices.json and pairing.json, shared between the server and the command line.

    The server reads the file again when the command line changed it (checked once a second at
    most), so a revoked phone is turned away at its next request.
    """

    def __init__(self, directory=None):
        self.dir = Path(directory) if directory else state_dir()
        self.path = self.dir / "devices.json"
        self.pairing_path = self.dir / "pairing.json"
        self._lock_path = self.dir / ".lock"
        self._devices = {}
        self._signature = None
        self._checked = 0.0
        self._flushed = time.monotonic()
        self._seen = {}  # id -> (last_seen, last_ip) not written yet
        self._mutex = threading.RLock()
        self.refresh(force=True)

    # file access

    @contextmanager
    def _file_lock(self):
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self):
        try:
            data = json.loads(self.path.read_text())
            return {d["id"]: d for d in data["devices"]}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError) as e:
            # an unreadable list must not let anybody in: it counts as empty
            log_event(f"devices.json could not be read, no device is accepted: {e}")
            return {}

    def _write(self, devices):
        payload = {"devices": sorted(devices.values(), key=lambda d: d["created"])}
        _write_private(self.path, json.dumps(payload, indent=2).encode())

    def _stat(self):
        try:
            st = self.path.stat()
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def refresh(self, force=False):
        with self._mutex:
            now = time.monotonic()
            if not force and now - self._checked < RELOAD_INTERVAL:
                return
            self._checked = now
            signature = self._stat()
            if not force and signature == self._signature:
                return
            self._signature = signature
            self._devices = self._read()
            for device_id, (seen, ip) in self._seen.items():
                if device_id in self._devices:
                    self._devices[device_id]["last_seen"] = seen
                    self._devices[device_id]["last_ip"] = ip

    @staticmethod
    def _normalize_device(device):
        out = dict(device)
        out["allowed_outputs"] = list(out.get("allowed_outputs") or [])
        out["menu"] = out.get("menu") is True  # phones paired before the menu existed: off
        return out

    # reading

    def all(self):
        self.refresh()
        return sorted(
            (self._normalize_device(d) for d in self._devices.values()),
            key=lambda d: d["created"],
        )

    def get(self, device_id):
        self.refresh()
        device = self._devices.get(device_id)
        return self._normalize_device(device) if device else None

    def find_by_token(self, token):
        self.refresh()
        wanted = hash_token(token)
        found = None
        for device in (
            self._devices.values()
        ):  # no early exit: the time does not tell which one matched
            if hmac.compare_digest(wanted, device["token_hash"]):
                found = device
        return self._normalize_device(found) if found else None

    def find(self, reference):
        """A device by id, id prefix or exact name; ValueError when none or several match."""
        self.refresh(force=True)
        reference = reference.strip()
        matches = [
            d
            for d in self._devices.values()
            if d["id"] == reference or d["name"].lower() == reference.lower()
        ] or [d for d in self._devices.values() if d["id"].startswith(reference)]
        if not reference or not matches:
            raise ValueError(f"no device matches {reference!r} (see: jfremote devices)")
        if len(matches) > 1:
            raise ValueError(
                f"{reference!r} matches {len(matches)} devices, use the id: "
                + ", ".join(d["id"] for d in matches)
            )
        return self._normalize_device(matches[0])

    # changing

    def _new_device(self, devices, name, permissions, ip):
        token = secrets.token_urlsafe(32)  # 256 bits
        device_id = secrets.token_hex(4)
        while device_id in devices:
            device_id = secrets.token_hex(4)
        now = time.time()
        device = {
            "id": device_id,
            "name": clean_name(name),
            "token_hash": hash_token(token),
            "permissions": permissions,
            "allowed_outputs": [],
            "menu": False,
            "created": now,
            "last_seen": now,
            "last_ip": ip or "",
        }
        devices[device_id] = device
        return device, token

    def revoke(self, reference):
        device = self.find(reference)
        with self._file_lock():
            devices = self._read()
            devices.pop(device["id"], None)
            self._write(devices)
        self.refresh(force=True)
        log_event(f"revoked device={_printable(device['name'])} id={device['id']}")
        return device

    def set_permissions(self, reference, permissions):
        if permissions not in PERMISSIONS:
            raise ValueError(f"access must be one of: {', '.join(PERMISSIONS)}")
        device = self.find(reference)
        with self._file_lock():
            devices = self._read()
            if device["id"] in devices:
                devices[device["id"]]["permissions"] = permissions
                self._write(devices)
        self.refresh(force=True)
        log_event(
            f"access device={_printable(device['name'])} id={device['id']} now={permissions}"
        )
        return self.get(device["id"]) or {**device, "permissions": permissions}

    def set_allowed_outputs(self, reference, outputs):
        cleaned = normalize_outputs(outputs)
        device = self.find(reference)
        with self._file_lock():
            devices = self._read()
            if device["id"] in devices:
                devices[device["id"]]["allowed_outputs"] = cleaned
                self._write(devices)
        self.refresh(force=True)
        log_event(
            f"outputs device={_printable(device['name'])} id={device['id']} "
            f"allowed={','.join(cleaned) or 'none'}"
        )
        return self.get(device["id"]) or {**device, "allowed_outputs": cleaned}

    def set_menu_access(self, reference, allowed):
        """Gives a phone the menu or takes it away (see MENU_ROUTES and MENU_COMMANDS)."""
        if not isinstance(allowed, bool):
            raise ValueError("menu access must be true or false")
        device = self.find(reference)
        with self._file_lock():
            devices = self._read()
            if device["id"] in devices:
                devices[device["id"]]["menu"] = allowed
                self._write(devices)
        self.refresh(force=True)
        log_event(
            f"menu device={_printable(device['name'])} id={device['id']} "
            f"now={'on' if allowed else 'off'}"
        )
        return self.get(device["id"]) or {**device, "menu": allowed}

    def rename(self, reference, new_name):
        cleaned = clean_name(new_name)
        device = self.find(reference)
        with self._file_lock():
            devices = self._read()
            if device["id"] in devices:
                devices[device["id"]]["name"] = cleaned
                self._write(devices)
        self.refresh(force=True)
        log_event(
            f"renamed device={_printable(device['name'])} -> {_printable(cleaned)} id={device['id']}"
        )
        return self.get(device["id"]) or {**device, "name": cleaned}

    def touch(self, device_id, ip):
        """Remember that a device was seen now; written to disk every LAST_SEEN_FLUSH seconds."""
        with self._mutex:
            now = time.time()
            self._seen[device_id] = (now, ip or "")
            if device_id in self._devices:
                self._devices[device_id]["last_seen"] = now
                self._devices[device_id]["last_ip"] = ip or ""
            if time.monotonic() - self._flushed >= LAST_SEEN_FLUSH:
                self.flush()

    def flush(self):
        """Write the last-seen times. The file is read again first: a revoked device stays revoked."""
        with self._mutex:
            self._flushed = time.monotonic()
            if not self._seen:
                return
            try:
                with self._file_lock():
                    devices = self._read()
                    for device_id, (seen, ip) in self._seen.items():
                        if device_id in devices:
                            devices[device_id]["last_seen"] = seen
                            devices[device_id]["last_ip"] = ip
                    self._write(devices)
            except OSError as e:
                print(f"[security] could not write the last-seen times: {e}")
                return
            self._seen.clear()
            self._signature = self._stat()

    # pairing

    def start_pairing(self, permissions=CONTROL, seconds=PAIR_SECONDS, menu=False):
        """Opens a pairing: returns (code, expiry). Only a hash of the code is stored. With `menu`
        the device may use the menu from the start, a browser is of no use without."""
        if permissions not in PERMISSIONS:
            raise ValueError(f"access must be one of: {', '.join(PERMISSIONS)}")
        # short enough to type into a browser, and three guesses are all there are
        code = "".join(secrets.choice(CODE_LETTERS) for _ in range(10))
        expires = time.time() + seconds
        data = {
            "code_hash": hash_token(code),
            "expires": expires,
            "permissions": permissions,
            "menu": menu is True and permissions == CONTROL,
            "wrong": 0,
        }
        with self._file_lock():
            _write_private(self.pairing_path, json.dumps(data).encode())
        return code, expires

    def pending_pairing(self):
        """The open pairing (a dict) or None; one that ran out is removed."""
        try:
            data = json.loads(self.pairing_path.read_text())
            if time.time() < float(data["expires"]):
                return data
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.close_pairing()
        return None

    def close_pairing(self):
        with self._file_lock():
            try:
                self.pairing_path.unlink()
            except FileNotFoundError:
                pass

    def pair_device(self, code, name, ip):
        """Turns a correct, unused code into a device: returns (device, token).

        PairingClosed when no pairing is open, PairingRejected for a wrong code (the third wrong
        code closes the pairing). A code works once.
        """
        with self._file_lock():
            try:
                pending = json.loads(self.pairing_path.read_text())
                if time.time() >= float(pending["expires"]):
                    raise ValueError("expired")
            except FileNotFoundError:
                raise PairingClosed() from None
            except (OSError, ValueError, KeyError, TypeError):
                try:
                    self.pairing_path.unlink()
                except FileNotFoundError:
                    pass
                raise PairingClosed() from None

            if not hmac.compare_digest(hash_token(code), pending["code_hash"]):
                pending["wrong"] = int(pending.get("wrong", 0)) + 1
                if pending["wrong"] >= PAIR_MAX_WRONG_CODES:
                    self.pairing_path.unlink()
                else:
                    _write_private(self.pairing_path, json.dumps(pending).encode())
                raise PairingRejected()

            self.pairing_path.unlink()
            devices = self._read()
            device, token = self._new_device(devices, name, pending["permissions"], ip)
            if pending.get("menu") is True:
                devices[device["id"]]["menu"] = device["menu"] = True
            self._write(devices)
        self.refresh(force=True)
        return self._normalize_device(device), token


# --- who may do what ----------------------------------------------------------------------------


def allows(have, needed):
    return have == CONTROL or (have == VIEW and needed == VIEW)


# the page, whether this browser is paired, and what browsers ask for by themselves (there is none):
# that is no failed attempt
PUBLIC = (
    "/",
    "/web/session",
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
)


def required_permission(method, path):
    """What a request needs: None (nothing: the app's icon files), VIEW or CONTROL.

    The window list, the thumbnails and the icons that go with them are view; everything else,
    also a route that does not exist yet, is control.
    """
    if path.startswith("/static/"):
        return None
    if method in ("GET", "HEAD") and path in PUBLIC:
        return None
    if path == "/ws/windows":
        return VIEW
    if method in ("GET", "HEAD") and (
        path == "/api/windows" or path.startswith("/app_icon/")
    ):
        return VIEW
    return CONTROL


def bearer_token(headers):
    header = headers.get("Authorization", "")
    return header[7:].strip() if header.startswith("Bearer ") else ""


def cookie_token(headers):
    for part in headers.get("Cookie", "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value
    return ""


def same_origin(headers):
    """Whether a page of this server asks: another one could use the cookie of the browser."""
    host = headers.get("Host", "")
    return bool(host) and headers.get("Origin", "").lower() == f"https://{host}".lower()


class AttemptLimiter:
    """FAIL_LIMIT failed attempts within FAIL_WINDOW seconds lock an address out for LOCKOUT_SECONDS."""

    def __init__(self):
        self._fails = {}  # ip -> [times]
        self._locked = {}  # ip -> until (monotonic)
        self._mutex = threading.Lock()

    def locked_for(self, ip):
        """Seconds left of the lockout (0: not locked)."""
        with self._mutex:
            until = self._locked.get(ip)
            if until is None:
                return 0
            left = until - time.monotonic()
            if left <= 0:
                del self._locked[ip]
                self._fails.pop(ip, None)
                return 0
            return int(left) + 1

    def fail(self, ip):
        """Counts a failed attempt; True when it locked the address out."""
        with self._mutex:
            now = time.monotonic()
            if len(self._fails) > 1024:
                self._fails = {
                    k: [t for t in v if now - t < FAIL_WINDOW]
                    for k, v in self._fails.items()
                    if any(now - t < FAIL_WINDOW for t in v)
                }
            times = [t for t in self._fails.get(ip, []) if now - t < FAIL_WINDOW]
            times.append(now)
            self._fails[ip] = times
            if len(times) >= FAIL_LIMIT:
                self._locked[ip] = now + LOCKOUT_SECONDS
                return True
            return False

    def ok(self, ip):
        with self._mutex:
            self._fails.pop(ip, None)

    def locked_ips(self):
        """Currently locked-out addresses with remaining seconds."""
        now = time.monotonic()
        active = []
        with self._mutex:
            for ip, until in list(self._locked.items()):
                left = until - now
                if left <= 0:
                    del self._locked[ip]
                    self._fails.pop(ip, None)
                else:
                    active.append({"ip": ip, "seconds_left": int(left) + 1})
        active.sort(key=lambda item: item["seconds_left"], reverse=True)
        return active

    def unlock(self, ip=None):
        """Clear lockout for one IP, or all IPs when ip is None. Returns how many were cleared."""
        with self._mutex:
            if ip is None:
                count = len(self._locked)
                self._locked.clear()
                self._fails.clear()
                return count
            removed = 1 if self._locked.pop(ip, None) is not None else 0
            self._fails.pop(ip, None)
            return removed


class StreamSlots:
    """How many streams of each kind a device has open: a device gets MAX_STREAMS of a kind at a time."""

    def __init__(self, limit=MAX_STREAMS):
        self._limit = limit
        self._open = {}  # (device id, kind) -> count
        self._mutex = threading.Lock()

    def acquire(self, device_id, kind):
        """Takes a slot: False when the device has all of them in use."""
        with self._mutex:
            key = (device_id, kind)
            if self._open.get(key, 0) >= self._limit:
                return False
            self._open[key] = self._open.get(key, 0) + 1
            return True

    def release(self, device_id, kind):
        with self._mutex:
            key = (device_id, kind)
            left = self._open.get(key, 0) - 1
            if left > 0:
                self._open[key] = left
            else:
                self._open.pop(key, None)


def check_request(store, limiter, headers, ip, method, path):
    """Decides a request or websocket: (device, None) when it may go on, (None, failure) when not.

    A failure is (http status, message, seconds to wait or 0). Missing or wrong credentials count
    toward the lockout of the address; an address that is locked out is refused before its token
    is even looked at.
    """
    needed = required_permission(method, path)
    if needed is None:
        return None, None
    ip = ip or "?"
    left = limiter.locked_for(ip)
    if left:
        return None, (429, "too many failed attempts, try again later", left)

    token = bearer_token(headers)
    if not token and (cookie := cookie_token(headers)):
        asks_only = method in ("GET", "HEAD") and not path.startswith("/ws")
        if not asks_only and not same_origin(headers):
            log_event(f"refused ip={_printable(ip)} {method} {_printable(path)}: from another page")
            return None, (403, "asked by another page", 0)
        token = cookie
    device = store.find_by_token(token) if token else None
    if device is None:
        reason = "wrong token" if token else "no token"
        locked = limiter.fail(ip)
        log_event(
            f"failed attempt ip={_printable(ip)} {method} {_printable(path)}: {reason}"
            + (f" -> locked out for {LOCKOUT_SECONDS}s" if locked else "")
        )
        return None, (401, "unauthorized", 0)
    limiter.ok(ip)

    if not allows(device["permissions"], needed):
        log_event(
            f"refused device={_printable(device['name'])} ip={_printable(ip)} "
            f"{method} {_printable(path)}: needs {needed}, has {device['permissions']}"
        )
        return None, (403, f"this device is {device['permissions']} only", 0)

    if needs_menu(path) and not menu_allowed(device):
        log_event(
            f"refused device={_printable(device['name'])} ip={_printable(ip)} "
            f"{method} {_printable(path)}: menu access is off"
        )
        return None, (403, "menu access is off for this device", 0)

    store.touch(device["id"], ip)
    return device, None


def session_valid(store, device_id, needed, ip=None):
    """For a websocket that stays open: is the device still paired, and still allowed to do this?"""
    device = store.get(device_id)
    if device is None or not allows(device["permissions"], needed):
        return False
    store.touch(device_id, ip)
    return True


def handle_pair(store, limiter, ip, payload):
    """POST /pair: (http status, body). Works only while `jfremote pair` has a pairing open."""
    ip = ip or "?"
    left = limiter.locked_for(ip)
    if left:
        return 429, {
            "error": "too many failed attempts, try again later",
            "retry_after": left,
        }

    code = payload.get("code") if isinstance(payload, dict) else None
    name = payload.get("name") if isinstance(payload, dict) else None
    try:
        if not isinstance(code, str) or not code or len(code) > 128:
            raise PairingRejected()
        device, token = store.pair_device(code, name, ip)
    except (PairingClosed, PairingRejected) as e:
        locked = limiter.fail(ip)
        closed = isinstance(e, PairingClosed)
        log_event(
            f"failed pairing ip={_printable(ip)}: "
            + ("no pairing is open" if closed else "wrong code")
            + (f" -> locked out for {LOCKOUT_SECONDS}s" if locked else "")
        )
        message = (
            "pairing is not open: run `python jfremote.py pair` on the PC"
            if closed
            else "wrong pairing code"
        )
        return 403, {"error": message}

    limiter.ok(ip)
    log_event(
        f"paired device={_printable(device['name'])} id={device['id']} "
        f"access={device['permissions']} ip={_printable(ip)}"
    )
    notify("jfremote", f"{device['name']} was paired ({device['permissions']})")
    return 200, {
        "id": device["id"],
        "name": device["name"],
        "token": token,
        "permissions": device["permissions"],
    }


# --- small checks for the hardening fixes --------------------------------------------------------


def safe_filename(name):
    """The plain file name of an upload (no folders, no ..), or None when nothing usable is left."""
    if not isinstance(name, str):
        return None
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if (
        not name
        or name in (".", "..")
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
    ):
        return None
    if len(name.encode()) > 255:
        return None
    return name


def script_path(directory, name):
    """The path of a .py file directly inside `directory`, or None. Nothing outside it can be run."""
    if (
        not isinstance(name, str)
        or not name.endswith(".py")
        or name != os.path.basename(name)
        or name in (".", "..")
    ):
        return None
    path = os.path.join(directory, name)
    return path if os.path.isfile(path) else None


def clean_url(url):
    """The url as it may go into a command line for jff: an http or https link with no control characters.

    A link without a scheme gets https://. Other schemes (file:, steam:, ...) are refused: a
    phone has no business starting them on the PC.
    """
    if (
        not isinstance(url, str)
        or not url.strip()
        or len(url) > 2000
        or any(ord(c) < 32 or ord(c) == 127 for c in url)
    ):
        raise ValueError("invalid URL")
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError("only http and https links are accepted")
    return url


# --- the command line: pair, devices, revoke, access, outputs ------------------------------------


def _when(timestamp):
    if not timestamp:
        return "never"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))


def _default_host(ini):
    bind = str(ini.get("bind_address") or "").strip()
    if bind:
        return resolve_bind(bind), []
    wanted = allowed_networks(ini)
    candidates = [
        ip
        for name, ip in interface_addresses()
        if not any(bad in name.lower() for bad in ("tun", "tap", "vpn"))
    ]
    inside = [ip for ip in candidates if in_networks(ip, wanted)]
    candidates = inside + [ip for ip in candidates if ip not in inside]
    return (candidates[0] if candidates else None), candidates[1:]


def _print_qr(text):
    try:
        import segno

        segno.make(text, error="m").terminal(compact=True)
    except ImportError:
        print("(install segno to see a QR code here: pip install segno)")
    except Exception as e:  # a terminal that cannot draw it
        print(f"(could not draw the QR code: {e})")


def open_pairing(store, ini, permissions, host=None, port=None, menu=False):
    """Opens a pairing and returns what the QR carries.

    A dict: `uri`, `host`, `port`, `fp`, `bt` (the Bluetooth adapter, "" without one), `bt_missing`
    (Bluetooth is on in the ini but no adapter was found), `others` (more addresses of this PC),
    `code` and `expires`. PairingSetupError when this PC's address cannot be found.
    """
    others = []
    if not host:
        host, others = _default_host(ini)
    # `bluetooth = true`: the QR also says which Bluetooth adapter to look for
    bt = ""
    bluetooth_on = ini.get("bluetooth") is True
    if bluetooth_on:
        from jfremote_bluetooth import adapter_address

        bt = adapter_address()
    if not host and bt:
        # no network at all: the phone only needs a name for this PC, it connects by Bluetooth
        host = bt
    if not host:
        raise PairingSetupError("Could not find this PC's address: pass it with --host")
    port = port or DEFAULT_PORT
    _, _, fp = ensure_certificate()
    code, expires = store.start_pairing(permissions, menu=menu)
    uri = "jfremote://pair?" + urllib.parse.urlencode(
        {
            "v": 1,
            "host": host,
            "port": port,
            "fp": fp,
            "code": code,
            **({"bt": bt} if bt else {}),
        }
    )
    return {
        "uri": uri,
        "host": host,
        "port": port,
        "fp": fp,
        "bt": bt,
        "bt_missing": bluetooth_on and not bt,
        "others": others,
        "code": code,
        "expires": expires,
    }


def typed_code(code):
    return f"{code[:5]}-{code[5:]}"


def cmd_pair(args, ini, store):
    permissions = VIEW if args.view_only else CONTROL
    try:
        info = open_pairing(store, ini, permissions, args.host, args.port)
    except PairingSetupError as e:
        print(e)
        return 1
    host, port, fp, bt = info["host"], info["port"], info["fp"], info["bt"]
    others, expires, uri = info["others"], info["expires"], info["uri"]
    code_hash = hash_token(info["code"])
    before = {d["id"] for d in store.all()}

    if info["bt_missing"]:
        print("Bluetooth is on in the ini, but there is no adapter (bluetoothctl show)\n")
    print("PHONE: scan this in the jfconnect app (Settings)\n")
    _print_qr(uri)
    print(f"\nor paste this link in it:\n{uri}\n")
    if bt:
        print(f"Over Bluetooth ({bt}) the phone has to be paired with this PC first")
    if others:
        print(f"Other addresses of this PC, for --host: {', '.join(others)}")
    print(f"Certificate: {fp[:16]}…")
    if permissions == VIEW:
        print("View only: it may watch the windows, a browser needs more")
    try:
        probe = socket.create_connection((host, port), timeout=0.5)
        probe.close()
    except OSError:
        print(f"Warning: nothing answers on {host}:{port} yet, is jfremote running?")
    bold, plain = ("\033[1m", "\033[0m") if sys.stdout.isatty() else ("", "")
    line = "─" * 44
    # last, where the eyes are
    print(
        f"\n{line}\n\n"
        "  BROWSER on another computer\n\n"
        f"  Open   {bold}https://{host}:{port}{plain}\n"
        f"  Code   {bold}{typed_code(info['code'])}{plain}\n\n"
        f"{line}\n"
        f"Works once, for {PAIR_SECONDS // 60} minutes. Ctrl+C cancels.",
        flush=True,
    )

    try:
        while time.time() < expires:
            time.sleep(0.5)
            pending = store.pending_pairing()
            if pending is None or pending.get("code_hash") != code_hash:
                store.refresh(force=True)
                new = [d for d in store.all() if d["id"] not in before]
                if new:
                    print(
                        f"\nPaired: {new[0]['name']} (id {new[0]['id']}, {new[0]['permissions']})"
                    )
                    print(
                        "Allowed outputs: none (allow outputs via plugin Security tab, admin page, or `outputs` command)."
                    )
                    return 0
                print(
                    "\nPairing was closed (too many wrong codes, or another `pair` replaced it)."
                )
                return 1
        store.close_pairing()
        print("\nThe code expired. Run `pair` again.")
        return 1
    except KeyboardInterrupt:
        store.close_pairing()
        print("\nCancelled.")
        return 1


def cmd_devices(args, ini, store):
    devices = store.all()
    if not devices:
        print("No paired devices. Pair one with: python jfremote.py pair")
        return 0
    rows = [
        ("ID", "NAME", "ACCESS", "MENU", "OUTPUTS", "PAIRED", "LAST SEEN", "LAST IP")
    ]
    for d in devices:
        allowed = ", ".join(d.get("allowed_outputs") or []) or "none"
        rows.append(
            (
                d["id"],
                d["name"],
                d["permissions"],
                "on" if d.get("menu") else "off",
                allowed,
                _when(d["created"]),
                _when(d["last_seen"]),
                d["last_ip"] or "-",
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    print("\nLast seen is written to disk every 30 seconds.")
    return 0


def cmd_revoke(args, ini, store):
    try:
        device = store.revoke(args.device)
    except ValueError as e:
        print(e)
        return 1
    print(
        f"Revoked {device['name']} (id {device['id']}). It is turned away at its next request."
    )
    return 0


def cmd_access(args, ini, store):
    try:
        device = store.set_permissions(args.device, args.level)
    except ValueError as e:
        print(e)
        return 1
    print(f"{device['name']} (id {device['id']}) now has {args.level} access.")
    return 0


def cmd_menu(args, ini, store):
    try:
        device = store.set_menu_access(args.device, args.state == "on")
    except ValueError as e:
        print(e)
        return 1
    print(f"{device['name']} (id {device['id']}) menu access is now {args.state}.")
    return 0


def cmd_outputs(args, ini, store):
    try:
        device = store.set_allowed_outputs(args.device, args.outputs)
    except ValueError as e:
        print(e)
        return 1
    allowed = device.get("allowed_outputs") or []
    label = ", ".join(allowed) if allowed else "none (all outputs blocked)"
    print(f"{device['name']} (id {device['id']}) allowed outputs: {label}")
    return 0


def admin_info_path():
    """Where the running server leaves the admin page's link (see jfremote_admin.py)."""
    return state_dir() / "admin.json"


def cmd_admin(args, ini, store):
    try:
        info = json.loads(admin_info_path().read_text())
        pid, url = int(info["pid"]), str(info["url"])
        try:
            os.kill(pid, 0)
        except PermissionError:
            pass  # it runs, as another user
    except (OSError, ValueError, KeyError, TypeError):
        print(
            "The admin page is not running: start jfremote first (admin_port = 0 in the ini turns it off)."
        )
        return 1
    print(f"Admin page: {url}")
    print("The link works once, run this command again for a new one.")
    if not args.no_open:
        import webbrowser

        webbrowser.open(url)
    return 0


def cmd_rotate_cert(args, ini, store):
    devices = store.all()
    if not args.yes:
        print(
            "This makes a new server certificate and revokes every paired phone: phones pin the\n"
            "certificate, so none could connect to the new one, and the tokens that went through\n"
            "a leaked key must not stay valid."
        )
        print(
            f"{len(devices)} device(s) would be revoked. Run it again with --yes to do it."
        )
        return 1
    for device in devices:
        store.revoke(device["id"])
    store.close_pairing()  # a QR on screen carries the old fingerprint
    for name in ("cert.pem", "key.pem"):
        (state_dir() / name).unlink(missing_ok=True)
    _, _, fp = ensure_certificate()
    log_event("rotated the server certificate")
    print(f"New certificate, fingerprint {fp}")
    print(
        "Restart jfremote (a running server keeps the old certificate), then pair the phones again."
    )
    return 0


def cmd_service(args, ini, store):
    import jfremote_service as service

    if args.state == "wait":
        return service.wait()
    return service.turn_on(DEFAULT_PORT) if args.state == "on" else service.turn_off()


def cmd_restart(args, ini, store):
    import jfremote_service as service

    return service.restart()


def cli_main(argv, ini_paths=None):
    parser = argparse.ArgumentParser(
        prog="jfremote.py",
        description="Manage the phones that may use jfremote. Without a command the server starts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    pair = sub.add_parser(
        "pair", help="show a QR code that pairs one phone (valid for 5 minutes)"
    )
    pair.add_argument(
        "--view-only", action="store_true", help="the phone may only see the windows"
    )
    pair.add_argument(
        "--host", help="the address to put in the QR (default: this PC's address)"
    )
    pair.add_argument(
        "--port", type=int, help=f"the server's port (default {DEFAULT_PORT})"
    )
    pair.set_defaults(run=cmd_pair)

    devices = sub.add_parser("devices", help="list the paired phones")
    devices.set_defaults(run=cmd_devices)

    revoke = sub.add_parser("revoke", help="remove a paired phone")
    revoke.add_argument("device", help="its id or name (see `devices`)")
    revoke.set_defaults(run=cmd_revoke)

    access = sub.add_parser("access", help="change what a paired phone may do")
    access.add_argument("device", help="its id or name")
    access.add_argument(
        "level", choices=PERMISSIONS, help="view: windows only, control: everything"
    )
    access.set_defaults(run=cmd_access)

    menu_cmd = sub.add_parser(
        "menu", help="let a paired phone use the menu (apps, Steam, commands) or not"
    )
    menu_cmd.add_argument("device", help="its id or name")
    menu_cmd.add_argument("state", choices=("on", "off"), help="off is the default")
    menu_cmd.set_defaults(run=cmd_menu)

    outputs_cmd = sub.add_parser(
        "outputs", help="set which outputs a paired phone may see (empty blocks all)"
    )
    outputs_cmd.add_argument("device", help="its id or name")
    outputs_cmd.add_argument(
        "outputs",
        nargs="*",
        help="output names (e.g. TRANSIENT-1 DP-1); omit to block all",
    )
    outputs_cmd.set_defaults(run=cmd_outputs)

    rotate = sub.add_parser(
        "rotate-cert", help="make a new server certificate and revoke every phone"
    )
    rotate.add_argument(
        "--yes",
        action="store_true",
        help="do it (without it only says what would happen)",
    )
    rotate.set_defaults(run=cmd_rotate_cert)

    admin = sub.add_parser(
        "admin", help="open the admin page of the running server in the browser"
    )
    admin.add_argument("--no-open", action="store_true", help="only print the link")
    admin.set_defaults(run=cmd_admin)

    service = sub.add_parser(
        "service", help="let systemd run jfremote, from every login on, or not"
    )
    service.add_argument(
        "state", choices=("on", "off", "wait"), help="wait: until jff runs, for the service itself"
    )
    service.set_defaults(run=cmd_service)

    restart = sub.add_parser("restart", help="restart the service")
    restart.set_defaults(run=cmd_restart)

    args = parser.parse_args(argv)
    ini = load_ini(ini_paths or [os.path.expanduser("~/.config/jfremote/config.ini")])
    return args.run(args, ini, DeviceStore())


if __name__ == "__main__":
    sys.exit(cli_main(sys.argv[1:]))
