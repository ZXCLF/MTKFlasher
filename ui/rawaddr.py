# -*- coding: utf-8 -*-
"""按物理地址读写分区（纯逻辑，不依赖 Qt / 设备，可离线单测）。

把「单元 + 起始地址 + 大小 + 文件」校验后拼成一条 mtkclient 的 ro / wo 命令。
绝对地址绕过 GPT 分区名定位，写错位置会损坏数据甚至变砖，因此所有参数校验
集中在本模块，调用方只需展示返回的计划。

安全边界：
    - 不设硬上限：mtkclient 的 ro/wo 内部自行分块；超过 SOFT_LIMIT 仅由
      调用方提示耗时与风险。
    - 写入源文件不能是 Android sparse 镜像，也不能大于指定范围。
    - boot1/boot2 写入不得超过该硬件区容量；USER 区读写范围不得超过整盘容量。
"""
import os
import re

from .sparse import is_sparse

# 存储单元 → mtkclient --parttype；USER 区不传该参数（默认 user）。
UNITS = {
    "USER": None,
    "BOOT_1": "boot1",
    "BOOT_2": "boot2",
}

SOFT_LIMIT = 0x1000000  # 16MB：超过仅提示"范围较大、耗时长"

_HEX_RE = re.compile(r"[0-9A-Fa-f]+")


def _hex(v, name):
    """接受 int 或（可带 0x 前缀的）十六进制字符串，返回 int。"""
    if isinstance(v, int):
        return v
    text = str(v or "").strip()
    if not text:
        raise ValueError("%s 不能为空" % name)
    if text[:2].lower() == "0x":
        text = text[2:]
    if not _HEX_RE.fullmatch(text):
        raise ValueError("%s 不是十六进制数：%s" % (name, v))
    return int(text, 16)


def _check_write_source(path, size):
    """写入方向：源文件必须存在、不是 sparse、且不超过指定大小。"""
    if not os.path.isfile(path):
        raise ValueError("写入源文件不存在：%s" % path)
    # sparse 文件落盘的是稀疏头与块元数据，裸写会把它当真实数据写进分区。
    if is_sparse(path):
        raise ValueError(
            "写入源文件是 Android sparse 镜像（%s）：\n"
            "裸写会把稀疏元数据当成真实数据，目标区域直接损坏。"
            "请先展开成 raw 再写入。" % path)
    actual = os.path.getsize(path)
    if actual > size:
        raise ValueError("源文件（%d 字节）大于指定大小（%d 字节）" % (actual, size))


def _check_bounds(parttype, start, size, write, region_size, disk_size):
    """校验写入范围不越过引导区 / 整盘容量。"""
    if parttype and write and region_size and size > region_size:
        raise ValueError(
            "写入范围 %d 字节超过 %s 引导区容量 %d 字节：\n"
            "boot 区走裸写、不按区容量截断，超出部分会溢出覆盖相邻存储导致硬砖。"
            % (size, parttype, region_size))
    # boot1/boot2 是独立硬件区，start 相对该区起点，不按整盘容量判断。
    if not parttype and disk_size and start + size > disk_size:
        raise ValueError(
            "写入/读取范围越界：起始 0x%x + 大小 0x%x = 0x%x 超过整盘容量 0x%x。\n"
            "绝对地址可寻址到盘尾之外，越界操作的后果不可预期。"
            "请确认起始地址与大小（整盘容量取自设备实测）。"
            % (start, size, start + size, disk_size))


def prepare(unit, start, size, filename, write=False, region_size=0,
            disk_size=0):
    """校验参数并生成一条 mtkclient ro/wo 命令。

    unit        — USER / BOOT_1 / BOOT_2（决定 --parttype）
    start       — 起始绝对地址（hex 字符串或 int）
    size        — 字节数（hex 字符串或 int），必须 > 0
    filename    — 读取的输出文件 / 写入的源文件（转为绝对路径）
    write       — False=读取（ro），True=写入（wo）
    region_size — 写入 boot 硬件区时的实际容量（0 = 未知，跳过校验）
    disk_size   — USER 单元的整盘容量（0 = 未知，跳过校验）

    返回 {unit, parttype, start, size, file, args}，args 可直接交给引擎执行；
    校验失败抛 ValueError，由调用方转成界面提示。
    """
    unit = str(unit or "USER").upper()
    if unit not in UNITS:
        raise ValueError("未知单元：%s" % unit)
    parttype = UNITS[unit]
    start_i = _hex(start, "起始地址")
    size_i = _hex(size, "大小")
    if size_i <= 0:
        raise ValueError("大小必须大于 0")
    if not filename:
        raise ValueError("文件名不能为空")
    path = os.path.abspath(filename)
    if write:
        _check_write_source(path, size_i)
    _check_bounds(parttype, start_i, size_i, write, region_size, disk_size)
    args = ["wo" if write else "ro", "0x%x" % start_i, "0x%x" % size_i, path]
    if parttype:
        args += ["--parttype", parttype]
    return {"unit": unit, "parttype": parttype, "start": start_i, "size": size_i,
            "file": path, "args": args}


def describe(unit, start, size):
    """生成确认框 / 日志里显示的地址描述。"""
    return "%s 起始 0x%x，大小 0x%x（%d 字节）" % (
        str(unit).upper(), int(start), int(size), int(size))
