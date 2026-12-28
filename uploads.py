"""Files from the phone, of any size: they arrive in pieces and go straight to the disk.

A piece says where in the file it belongs, so the phone can send one again when the connection
broke and it does not know whether it arrived. The file has a hidden name in the folder it goes
to until it is whole.
"""

import os
import shutil
import threading
import time
import uuid

# one request; the phone is told how big its pieces may be
CHUNK = 2 * 1024 * 1024
# a phone that went away for this long is not coming back for its file
IDLE_S = 3600
PREFIX, SUFFIX = ".jfremote-", ".part"


class UploadError(Exception):
    """What went wrong, in words for the phone."""


def size_text(size):
    for unit in ("bytes", "KB", "MB"):
        if size < 1000:
            return f"{size:.0f} {unit}"
        size /= 1000
    return f"{size:.1f} GB"


class Upload:
    def __init__(self, device, directory, name):
        self.device = device
        self.directory = directory
        self.name = name
        self.lock = threading.Lock()
        self.received = 0
        self.saved = None
        self.used = time.monotonic()
        self.part = os.path.join(directory, f"{PREFIX}{uuid.uuid4().hex}{SUFFIX}")
        self.file = open(self.part, "xb", buffering=0)

    def drop(self):
        with self.lock:
            if self.saved is None:
                self.file.close()
                try:
                    os.unlink(self.part)
                except OSError:
                    pass


class Uploads:
    """The files on their way. Everything here blocks: run it in a thread."""

    def __init__(self):
        self._uploads = {}
        self._lock = threading.Lock()

    def begin(self, device, directory, name, size=None):
        self._forget_idle()
        self._clean(directory)
        free = shutil.disk_usage(directory).free
        if size and size > free:
            raise UploadError(
                f"not enough space on the PC: {name} has {size_text(size)}, {size_text(free)} are free"
            )
        upload = Upload(device, directory, name)
        key = uuid.uuid4().hex
        with self._lock:
            self._uploads[key] = upload
        return key

    def write(self, key, device, at, data):
        """Adds a piece that starts at byte `at`. Returns how much of the file is here."""
        upload = self._get(key, device)
        with upload.lock:
            if at + len(data) <= upload.received or upload.saved:
                return upload.received  # its answer got lost: it is here already
            if at != upload.received:
                raise UploadError("a part of the file is missing")
            try:
                left = memoryview(data)
                while left:
                    left = left[upload.file.write(left) :]
            except (OSError, ValueError) as e:
                # the next try starts where this one did
                try:
                    upload.file.seek(at)
                    upload.file.truncate(at)
                except (OSError, ValueError):
                    pass
                raise UploadError(getattr(e, "strerror", None) or "could not write the file")
            upload.received += len(data)
            return upload.received

    def finish(self, key, device, size):
        """Gives the whole file its name, never the one of a file that exists. (name, folder)"""
        upload = self._get(key, device)
        with upload.lock:
            if upload.saved is None:
                if size != upload.received:
                    raise UploadError("a part of the file is missing")
                try:
                    upload.file.close()
                    name = self._free_name(upload.directory, upload.name)
                    target = os.path.join(upload.directory, name)
                    try:
                        os.replace(upload.part, target)
                    except OSError:
                        os.unlink(target)
                        raise
                except OSError as e:
                    raise UploadError(e.strerror or "could not save the file")
                upload.saved = name
            return upload.saved, upload.directory

    def cancel(self, key, device):
        upload = self._get(key, device)
        with self._lock:
            self._uploads.pop(key, None)
        upload.drop()

    def _get(self, key, device):
        with self._lock:
            upload = self._uploads.get(key)
        if upload is None or upload.device != device:
            raise UploadError("jfremote was restarted or gave up on this file: send it again")
        upload.used = time.monotonic()
        return upload

    @staticmethod
    def _free_name(directory, name):
        """Takes a name that is free: a second shot.png becomes shot (1).png."""
        stem, ext = os.path.splitext(name)
        candidate, n = name, 0
        while True:
            try:
                open(os.path.join(directory, candidate), "xb").close()
                return candidate
            except FileExistsError:
                n += 1
                candidate = f"{stem} ({n}){ext}"

    def _forget_idle(self):
        now = time.monotonic()
        with self._lock:
            idle = [k for k, u in self._uploads.items() if now - u.used > IDLE_S]
            dropped = [self._uploads.pop(k) for k in idle]
        for upload in dropped:
            upload.drop()

    def _clean(self, directory):
        """Halves of files that an earlier run left behind."""
        with self._lock:
            ours = {u.part for u in self._uploads.values()}
        for entry in os.scandir(directory):
            if not (entry.name.startswith(PREFIX) and entry.name.endswith(SUFFIX)):
                continue
            try:
                if entry.path not in ours and time.time() - entry.stat().st_mtime > IDLE_S:
                    os.unlink(entry.path)
            except OSError:
                pass
