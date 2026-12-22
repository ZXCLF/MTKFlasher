# -*- coding: utf-8 -*-
"""MTK 原始绝对地址读写计划（纯逻辑，不碰设备、不碰 Qt，可离线单测）。

不直接访问设备，只生成 mtkclient 的 ro / wo 命令，并对地址和大小做校验。
用途：GPT 损坏时按物理偏移救数据、读裸 boot 区、调试等——绕过 GPT 分区名定位。

安全边界：
    - 不设硬上限：mtkclient 的 ro/wo 内部自行分块，单条命令可处理大范围。
    - 但大范围耗时长（USB/DA 传输），且绝对地址绕过 GPT 保护，写错位置可能损坏
      数据或变砖。故超过 SOFT_LIMIT 时由调用方（对话框/分区表页）提示耗时与风险，
      本模块只负责校验数值与生成命令，不代替确认。
"""
import os
import re

from .sparse import is_sparse

# 存储单元 → mtkclient --parttype。USER 区不传 --parttype（默认 user）。
UNITS = {
    "USER": None,
    "BOOT_1": "boot1",
    "BOOT_2": "boot2",
}
SOFT_LIMIT = 0x1000000  # 16MB：超过此值提示"范围较大、耗时长"，但不阻止


def _hex(v, name):
    """把 hex 字符串（可带 0x 前缀）或 int 解析成 int，校验非空且合法。"""
    if isinstance(v, int):
        return v
    s = str(v or "").strip()
    if not s:
        raise ValueError("%s 不能为空" % name)
    if s.lower().startswith("0x"):
        s = s[2:]
    if not re.fullmatch(r"[0-9a-fA-F]+", s):
        raise ValueError("%s 不是十六进制数：%s" % (name, v))
    return int(s, 16)


def prepare(unit, start, size, filename, write=False, region_size=0,
            disk_size=0):
    """校验参数并生成一条 mtkclient ro/wo 命令。

    unit     — USER / BOOT_1 / BOOT_2（决定 --parttype）
    start    — 起始绝对地址（hex 字符串或 int）
    size     — 字节数（hex 字符串或 int），必须 > 0；超过 SOFT_LIMIT(16MB)
               只由调用方提示耗时与风险，本函数不阻止
    filename — 读取的输出文件 / 写入的源文件（绝对路径）
    write    — False=读取（ro），True=写入（wo）
    region_size — 写入 boot 硬件区时该区的实际容量（0 = 未知，跳过校验）。
               boot1/boot2 走裸写、不 clamp 到区容量，超出会溢出覆盖相邻存储。
    disk_size — USER 单元的整盘容量（0 = 未知，跳过校验）。绝对地址可寻址到
               盘尾之外，引擎不会拦：它只按 DA 的 parttype 容量 clamp length，
               起始地址越界时行为取决于固件，故在这里先按「start+size ≤ 盘容量」把关。

    返回 dict：{unit, parttype, start, size, file, args}；args 可直接喂 run_command。
    校验失败抛 ValueError，由调用方（对话框）转成 notify_error。
    """
    unit = str(unit or "USER").upper()
    if unit not in UNITS:
        raise ValueError("未知单元：%s" % unit)
    start_i = _hex(start, "起始地址")
    size_i = _hex(size, "大小")
    if size_i <= 0:
        raise ValueError("大小必须大于 0")
    if not filename:
        raise ValueError("文件名不能为空")
    filename = os.path.abspath(filename)
    if write and not os.path.isfile(filename):
        raise ValueError("写入源文件不存在：%s" % filename)
    # sparse 源文件写不得：落盘的是稀疏头/块元数据，不是分区应有的 raw 数据。
    # 这里拦比 GUI 各页分别拦更可靠——裸写绕过 GPT，写坏哪一段都救不回来。
    if write and is_sparse(filename):
        raise ValueError(
            "写入源文件是 Android sparse 镜像（%s）：\n"
            "裸写会把稀疏元数据当成真实数据，目标区域直接损坏。"
            "请先展开成 raw 再写入。" % filename)
    if write and os.path.getsize(filename) > size_i:
        raise ValueError("源文件（%d 字节）大于指定大小（%d 字节）"
                         % (os.path.getsize(filename), size_i))
    parttype = UNITS[unit]
    if write and parttype and region_size and size_i > region_size:
        raise ValueError(
            "写入范围 %d 字节超过 %s 引导区容量 %d 字节：\n"
            "boot 区走裸写、不按区容量截断，超出部分会溢出覆盖相邻存储导致硬砖。"
            % (size_i, parttype, region_size))
    # USER 单元：范围必须落在整盘之内。绝对地址可越过盘尾，越界写的后果取决于
    # 固件（报错、回绕或覆盖 LU 之后的区域），都不可接受，故直接拒绝。
    if not parttype and disk_size and disk_size > 0:
        if start_i + size_i > disk_size:
            raise ValueError(
                "写入/读取范围越界：起始 0x%x + 大小 0x%x = 0x%x 超过整盘容量 0x%x。\n"
                "绝对地址可寻址到盘尾之外，越界操作的后果不可预期。"
                "请确认起始地址与大小（整盘容量取自设备实测）。"
                % (start_i, size_i, start_i + size_i, disk_size))
    args = ["wo" if write else "ro", "0x%x" % start_i, "0x%x" % size_i, filename]
    if parttype:
        args += ["--parttype", parttype]
    return {"unit": unit, "parttype": parttype, "start": start_i, "size": size_i,
            "file": filename, "args": args}


def describe(unit, start, size):
    """生成人可读的地址描述（用于确认框 / 日志）。"""
    return "%s 起始 0x%x，大小 0x%x（%d 字节）" % (
        str(unit).upper(), int(start), int(size), int(size))
