"""Tests: the networks phones may connect from (jfremote_security)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jfremote_security as sec  # noqa: E402


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("JFREMOTE_STATE_DIR", str(tmp_path))
    tmp_path.chmod(0o700)


def test_one_network_or_several():
    assert sec.parse_networks("192.168.1.0/24") == ["192.168.1.0/24"]
    assert sec.parse_networks(["192.168.1.7/24", "192.168.1.0/24", " 10.0.0.5 "]) == [
        "192.168.1.0/24",
        "10.0.0.5/32",
    ]


def test_a_mistake_lets_nobody_in():
    assert sec.parse_networks(["home", "", None, "0.0.0.0/0", "192.168.1.0/99"]) == []
    assert sec.parse_networks(None) == [] and not sec.in_networks("192.168.1.2", [])
    assert not sec.in_networks("", ["192.168.1.0/24"])


def test_the_panels_choice_goes_before_the_ini():
    ini = {"local_network_range": ["192.168.0.0/24", "192.168.1.0/24"]}
    assert sec.allowed_networks(ini) == ini["local_network_range"]
    sec.save_networks(["10.0.0.0/8"])
    assert sec.allowed_networks(ini) == ["10.0.0.0/8"]
    assert sec.in_networks("10.2.3.4", sec.allowed_networks(ini))
    sec.save_networks([])
    assert sec.allowed_networks(ini) == []
