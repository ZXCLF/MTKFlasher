# -*- coding: utf-8 -*-
"""ui.ports 的纯逻辑单测（不依赖 Qt）。"""
from ui import ports


class _Info:
    def __init__(self, device, description):
        self.device = device
        self.description = description


def test_list_serial_ports_sorted_with_description_fallback(monkeypatch):
    from serial.tools import list_ports
    monkeypatch.setattr(list_ports, "comports", lambda: [
        _Info("COM7", "MediaTek PreLoader USB VCOM"),
        _Info("COM1", ""),
    ])
    assert ports.list_serial_ports() == [
        ("COM1", "COM1"),
        ("COM7", "MediaTek PreLoader USB VCOM"),
    ]


def test_is_mediatek_port():
    assert ports.is_mediatek_port("MediaTek PreLoader USB VCOM")
    assert ports.is_mediatek_port("preloader")
    assert not ports.is_mediatek_port("USB Serial Port")
    assert not ports.is_mediatek_port("")
    assert not ports.is_mediatek_port(None)


def test_pick_mediatek_port():
    found = [("COM1", "USB Serial Port"),
             ("COM7", "MediaTek PreLoader USB VCOM")]
    assert ports.pick_mediatek_port(found) == "COM7"
    assert ports.pick_mediatek_port([("COM1", "USB Serial Port")]) is None


def test_pick_new_port_prefers_mediatek():
    found = [("COM1", "USB Serial Port"),
             ("COM7", "MediaTek PreLoader USB VCOM")]
    assert ports.pick_new_port(found, {"COM1"}) == "COM7"


def test_pick_new_port_falls_back_to_first_new():
    found = [("COM1", "USB Serial Port"), ("COM3", "USB Serial Port")]
    assert ports.pick_new_port(found, {"COM1"}) == "COM3"


def test_pick_new_port_returns_none_when_nothing_new():
    assert ports.pick_new_port([("COM1", "USB Serial Port")], {"COM1"}) is None
    assert ports.pick_new_port([], set()) is None
