"""Tests: files from the phone in pieces (uploads)."""

import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uploads  # noqa: E402
from uploads import UploadError, Uploads  # noqa: E402


@pytest.fixture
def store():
    return Uploads()


def visible(folder):
    return sorted(p.name for p in folder.iterdir() if not p.name.startswith("."))


def test_a_file_arrives_in_pieces_and_shows_when_it_is_whole(store, tmp_path):
    key = store.begin("a", str(tmp_path), "film.mkv", 6)
    assert store.write(key, "a", 0, b"abc") == 3
    assert visible(tmp_path) == []
    assert store.write(key, "a", 3, b"def") == 6
    assert store.finish(key, "a", 6) == ("film.mkv", str(tmp_path))
    assert (tmp_path / "film.mkv").read_bytes() == b"abcdef"
    assert os.listdir(tmp_path) == ["film.mkv"]


def test_what_is_sent_twice_counts_once(store, tmp_path):
    key = store.begin("a", str(tmp_path), "x")
    store.write(key, "a", 0, b"abc")
    assert store.write(key, "a", 0, b"abc") == 3
    store.write(key, "a", 3, b"d")
    assert store.finish(key, "a", 4) == store.finish(key, "a", 4)
    assert (tmp_path / "x").read_bytes() == b"abcd"
    assert os.listdir(tmp_path) == ["x"]


def test_a_gap_is_refused(store, tmp_path):
    key = store.begin("a", str(tmp_path), "x")
    store.write(key, "a", 0, b"abc")
    with pytest.raises(UploadError):
        store.write(key, "a", 5, b"f")
    with pytest.raises(UploadError):
        store.finish(key, "a", 6)
    assert visible(tmp_path) == []


def test_no_file_is_replaced(store, tmp_path):
    (tmp_path / "shot.png").write_bytes(b"old")
    names = []
    for _ in range(2):
        key = store.begin("a", str(tmp_path), "shot.png")
        store.write(key, "a", 0, b"new")
        names.append(store.finish(key, "a", 3)[0])
    assert names == ["shot (1).png", "shot (2).png"]
    assert (tmp_path / "shot.png").read_bytes() == b"old"


def test_an_empty_file(store, tmp_path):
    key = store.begin("a", str(tmp_path), "empty", 0)
    store.finish(key, "a", 0)
    assert (tmp_path / "empty").read_bytes() == b""


def test_another_phone_cannot_touch_it(store, tmp_path):
    key = store.begin("a", str(tmp_path), "x")
    for call in (
        lambda: store.write(key, "b", 0, b"abc"),
        lambda: store.finish(key, "b", 0),
        lambda: store.cancel(key, "b"),
    ):
        with pytest.raises(UploadError):
            call()


def test_a_cancelled_file_leaves_nothing(store, tmp_path):
    key = store.begin("a", str(tmp_path), "x")
    store.write(key, "a", 0, b"abc")
    store.cancel(key, "a")
    assert os.listdir(tmp_path) == []
    with pytest.raises(UploadError):
        store.write(key, "a", 3, b"d")


def test_a_file_that_does_not_fit_is_refused_before_it_is_sent(store, tmp_path):
    with pytest.raises(UploadError, match="not enough space"):
        store.begin("a", str(tmp_path), "x", 10**18)
    assert os.listdir(tmp_path) == []


def test_what_was_left_behind_is_cleaned(store, tmp_path, monkeypatch):
    left = tmp_path / ".jfremote-old.part"
    left.write_bytes(b"half")
    os.utime(left, (0, 0))
    fresh = tmp_path / ".jfremote-new.part"
    fresh.write_bytes(b"half")
    key = store.begin("a", str(tmp_path), "x")
    assert not left.exists() and fresh.exists()
    store._uploads[key].used = time.monotonic() - uploads.IDLE_S - 1
    part = store._uploads[key].part
    store.begin("a", str(tmp_path), "y")
    assert not os.path.exists(part)


def test_a_full_disk_can_be_tried_again(store, tmp_path):
    key = store.begin("a", str(tmp_path), "x")
    store.write(key, "a", 0, b"abc")
    upload = store._uploads[key]
    real = upload.file

    class Full:
        def write(self, data):
            real.write(data[:1])
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(real, name)

    upload.file = Full()
    with pytest.raises(UploadError, match="No space left"):
        store.write(key, "a", 3, b"def")
    upload.file = real
    assert store.write(key, "a", 3, b"def") == 6
    store.finish(key, "a", 6)
    assert (tmp_path / "x").read_bytes() == b"abcdef"


def test_many_files_with_one_name_at_once(store, tmp_path):
    def send(n):
        key = store.begin("a", str(tmp_path), "x.txt")
        store.write(key, "a", 0, str(n).encode())
        store.finish(key, "a", len(str(n)))

    threads = [threading.Thread(target=send, args=(n,)) for n in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(int(p.read_bytes()) for p in tmp_path.iterdir()) == list(range(20))
