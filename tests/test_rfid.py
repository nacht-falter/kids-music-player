import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest
from unittest.mock import MagicMock, patch

from rfid import RfidReader


def _device(name):
    dev = MagicMock()
    dev.name = name
    dev.path = "/dev/input/event0"
    return dev


def test_requires_device_name_env(monkeypatch):
    monkeypatch.delenv("RFID_READER", raising=False)
    with pytest.raises(ValueError, match="RFID_READER"):
        RfidReader()


def test_finds_device_immediately(monkeypatch):
    monkeypatch.setenv("RFID_READER", "SYC ID&IC")
    dev = _device("Sycreader RFID Technology Co., Ltd SYC ID&IC USB Reader")

    with patch("rfid.list_devices", return_value=["/dev/input/event0"]), \
            patch("rfid.InputDevice", return_value=dev):
        reader = RfidReader()

    assert reader.device is dev


def test_a_missing_device_raises_at_once(monkeypatch):
    """Waiting for the reader is main's job; it keeps the buttons alive meanwhile"""
    monkeypatch.setenv("RFID_READER", "SYC ID&IC")

    with patch("rfid.list_devices", return_value=[]):
        with pytest.raises(FileNotFoundError, match="SYC ID&IC"):
            RfidReader()


def test_non_matching_devices_are_closed(monkeypatch):
    """Otherwise every retry sweep leaks a file descriptor per device"""
    monkeypatch.setenv("RFID_READER", "SYC ID&IC")
    other = _device("Some Keyboard")
    wanted = _device("SYC ID&IC USB Reader")

    with patch("rfid.list_devices", return_value=["/dev/input/event0",
                                                  "/dev/input/event1"]), \
            patch("rfid.InputDevice", side_effect=[other, wanted]):
        reader = RfidReader()

    assert reader.device is wanted
    other.close.assert_called_once()
    wanted.close.assert_not_called()
