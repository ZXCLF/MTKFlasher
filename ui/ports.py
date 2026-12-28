# -*- coding: utf-8 -*-
"""串口枚举与选择（纯逻辑，不依赖 Qt）。

界面层只关心两件事：现在有哪些口、新出现的口里该连哪一个。
优先 MediaTek / Preloader 口——preloader 握手窗口极短，选错口就等于错过。
"""


def list_serial_ports():
    """枚举当前系统串口，返回按设备名排序的 [(设备名, 描述)]。"""
    from serial.tools import list_ports
    found = list_ports.comports()
    return sorted(((info.device, info.description or info.device)
                   for info in found), key=lambda item: item[0])


def is_mediatek_port(description):
    """描述里带 MediaTek / Preloader 的视为待优先连接的设备口。"""
    text = (description or "").lower()
    return "mediatek" in text or "preloader" in text


def pick_mediatek_port(ports):
    """返回第一个 MediaTek/Preloader 口；没有返回 None。"""
    for device, description in ports:
        if is_mediatek_port(description):
            return device
    return None


def pick_new_port(ports, known):
    """在 ports 里挑一个不在 known 中的口：MediaTek/Preloader 优先，其次第一个。

    known 是开始监听前的端口基线。返回设备名；没有新口返回 None。
    """
    fresh = [(device, description) for device, description in ports
             if device not in known]
    if not fresh:
        return None
    preferred = pick_mediatek_port(fresh)
    if preferred is not None:
        return preferred
    return fresh[0][0]
