# -*- coding: utf-8 -*-
"""ui.rawaddr 的纯逻辑单测。

覆盖：_hex 解析、prepare 的参数校验与命令拼装、describe 文案。
rawaddr 不碰设备、不碰 Qt，可完全离线测试。出错代价高（写错绝对地址会变砖），
故重点验证校验分支与生成的 ro/wo 命令正确。
"""
import os

import pytest

from ui import rawaddr


# ---------------- _hex 解析 ----------------

@pytest.mark.parametrize("value,expected", [
    ("0x1000", 0x1000),
    ("1000", 0x1000),          # 无前缀也按十六进制
    ("0X1000", 0x1000),        # 大写 0X
    ("  0x1000  ", 0x1000),    # 前后空白
    ("ABCDEF", 0xABCDEF),      # 大写十六进制字母
    (0x2000, 0x2000),          # 直接传 int
    (4096, 4096),
])
def test_hex_valid(value, expected):
    assert rawaddr._hex(value, "测试") == expected


@pytest.mark.parametrize("value", ["", "   ", None])
def test_hex_empty_raises(value):
    with pytest.raises(ValueError, match="不能为空"):
        rawaddr._hex(value, "测试")


@pytest.mark.parametrize("value", ["xyz", "0x12g", "12.5", "0x", "--", "0x10 00"])
def test_hex_invalid_raises(value):
    with pytest.raises(ValueError, match="不是十六进制数"):
        rawaddr._hex(value, "测试")


# ---------------- prepare: 读取(ro) ----------------

def test_prepare_read_user_builds_ro_command():
    out = "/tmp/out.bin"
    r = rawaddr.prepare("USER", "0x1000", "0x2000", out)
    assert r["unit"] == "USER"
    assert r["parttype"] is None              # USER 区不传 --parttype
    assert r["start"] == 0x1000
    assert r["size"] == 0x2000
    # prepare() 会把文件名转成绝对路径，期望值需按当前平台计算
    assert r["args"] == ["ro", "0x1000", "0x2000", os.path.abspath(out)]


def test_prepare_read_boot1_adds_parttype():
    r = rawaddr.prepare("BOOT_1", 0x0, 0x1000, "/tmp/out.bin")
    assert r["parttype"] == "boot1"
    assert r["args"][-2:] == ["--parttype", "boot1"]


def test_prepare_read_boot2_adds_parttype():
    r = rawaddr.prepare("BOOT_2", 0x0, 0x1000, "/tmp/out.bin")
    assert r["parttype"] == "boot2"
    assert r["args"][-2:] == ["--parttype", "boot2"]


def test_prepare_unit_case_insensitive_and_default():
    # 小写 + 省略 unit 时默认 USER
    assert rawaddr.prepare("user", 0x0, 0x10, "/tmp/o.bin")["unit"] == "USER"
    assert rawaddr.prepare(None, 0x0, 0x10, "/tmp/o.bin")["unit"] == "USER"


# ---------------- prepare: 写入(wo) 与源文件校验 ----------------

def test_prepare_write_builds_wo_command(tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * 0x100)
    r = rawaddr.prepare("USER", 0x0, 0x1000, str(src), write=True)
    assert r["args"][0] == "wo"
    assert r["file"] == str(src)


def test_prepare_write_source_missing_raises(tmp_path):
    with pytest.raises(ValueError, match="不存在"):
        rawaddr.prepare("USER", 0x0, 0x1000, str(tmp_path / "nope.bin"), write=True)


def test_prepare_write_source_larger_than_size_raises(tmp_path):
    src = tmp_path / "big.bin"
    src.write_bytes(b"x" * 0x200)
    # 指定 size(0x100) 小于源文件(0x200) -> 拒绝，防止越界写
    with pytest.raises(ValueError, match="大于指定大小"):
        rawaddr.prepare("USER", 0x0, 0x100, str(src), write=True)


def test_prepare_write_rejects_sparse_source(tmp_path):
    """sparse 源文件写不得：落盘的是稀疏头/块元数据，目标区域直接损坏。

    裸写绕过 GPT，写坏哪一段都救不回来，故这道拦截放在 prepare() 这个
    唯一的参数校验入口，GUI 各页无需各写一份。
    """
    src = tmp_path / "sparse.img"
    src.write_bytes(b"\x3a\xff\x26\xed" + b"\x00" * 0xFC)
    with pytest.raises(ValueError, match="sparse"):
        rawaddr.prepare("USER", 0x0, 0x1000, str(src), write=True)


def test_prepare_read_of_sparse_file_is_allowed(tmp_path):
    # 读方向不受限：sparse 文件也可以作为读取目标（输出文件内容无所谓）
    dst = tmp_path / "out.bin"
    dst.write_bytes(b"\x3a\xff\x26\xed" + b"\x00" * 0xFC)
    r = rawaddr.prepare("USER", 0x0, 0x100, str(dst), write=False)
    assert r["args"][0] == "ro"


def test_prepare_write_source_equal_to_size_ok(tmp_path):
    src = tmp_path / "exact.bin"
    src.write_bytes(b"x" * 0x100)
    # 源文件恰好等于 size -> 允许
    r = rawaddr.prepare("USER", 0x0, 0x100, str(src), write=True)
    assert r["size"] == 0x100


# ---------------- prepare: 校验分支 ----------------

@pytest.mark.parametrize("unit", ["BAD", "EMMC", "0x1"])
def test_prepare_unknown_unit_raises(unit):
    with pytest.raises(ValueError, match="未知单元"):
        rawaddr.prepare(unit, 0x0, 0x10, "/tmp/o.bin")


def test_prepare_bad_start_raises():
    with pytest.raises(ValueError, match="起始地址"):
        rawaddr.prepare("USER", "0xzz", 0x10, "/tmp/o.bin")


def test_prepare_bad_size_raises():
    with pytest.raises(ValueError, match="大小"):
        rawaddr.prepare("USER", 0x0, "0xzz", "/tmp/o.bin")


def test_prepare_zero_size_raises():
    with pytest.raises(ValueError, match="大于 0"):
        rawaddr.prepare("USER", 0x0, 0x0, "/tmp/o.bin")


def test_prepare_negative_size_raises():
    with pytest.raises(ValueError, match="大于 0"):
        rawaddr.prepare("USER", 0x0, -0x10, "/tmp/o.bin")


def test_prepare_empty_filename_raises():
    with pytest.raises(ValueError, match="文件名不能为空"):
        rawaddr.prepare("USER", 0x0, 0x10, "")


def test_prepare_filename_made_absolute(tmp_path):
    r = rawaddr.prepare("USER", 0x0, 0x10, "relative.bin")
    assert os.path.isabs(r["file"])


# ---------------- describe ----------------

def test_describe_format():
    text = rawaddr.describe("USER", 0x1000, 0x2000)
    assert "USER" in text
    assert "0x1000" in text
    assert "0x2000" in text
    assert str(0x2000) in text      # 字节数


def test_prepare_soft_limit_not_enforced():
    # SOFT_LIMIT(16MB) 只是提示阈值，不阻止更大 size（由调用方提示风险）
    r = rawaddr.prepare("USER", 0x0, rawaddr.SOFT_LIMIT * 2, "/tmp/o.bin")
    assert r["size"] == rawaddr.SOFT_LIMIT * 2


def test_boot_region_write_over_capacity_rejected(tmp_path):
    # boot1/boot2 走裸写、不按区容量截断：超出会溢出覆盖相邻存储 => 硬砖。
    src = tmp_path / "pl.bin"
    src.write_bytes(b"\x00" * 0x1000)
    with pytest.raises(ValueError) as e:
        rawaddr.prepare("BOOT_1", "0x0", "0x200000", str(src), write=True,
                        region_size=0x100000)
    assert "引导区容量" in str(e.value)


def test_boot_region_write_within_capacity_ok(tmp_path):
    src = tmp_path / "pl.bin"
    src.write_bytes(b"\x00" * 0x1000)
    plan = rawaddr.prepare("BOOT_1", "0x0", "0x1000", str(src), write=True,
                           region_size=0x100000)
    assert plan["parttype"] == "boot1"
    assert plan["args"][0] == "wo"


def test_user_unit_ignores_region_size(tmp_path):
    # USER 区不是 boot 硬件区，容量上限不适用
    src = tmp_path / "x.bin"
    src.write_bytes(b"\x00" * 0x1000)
    plan = rawaddr.prepare("USER", "0x0", "0x200000", str(src), write=True,
                           region_size=0x100000)
    assert plan["parttype"] is None


def test_boot_region_read_not_limited(tmp_path):
    # 读取由引擎 clamp，不需要在这层拦
    plan = rawaddr.prepare("BOOT_2", "0x0", "0x200000", str(tmp_path / "o.bin"),
                           write=False, region_size=0x100000)
    assert plan["args"][0] == "ro"


# ---------------- USER 单元的整盘越界校验 ----------------
# 绝对地址可寻址到盘尾之外；引擎只按 parttype 容量 clamp length，起始地址越界
# 的行为取决于固件（报错 / 回绕 / 覆盖 LU 之后的区域），都不可接受。

def test_user_write_past_disk_end_rejected(tmp_path):
    src = tmp_path / "x.bin"
    src.write_bytes(b"\x00" * 0x1000)
    with pytest.raises(ValueError) as e:
        rawaddr.prepare("USER", "0x10000000", "0x1000", str(src), write=True,
                        disk_size=0x10000100)
    assert "越界" in str(e.value)


def test_user_write_exactly_at_disk_end_ok(tmp_path):
    src = tmp_path / "x.bin"
    src.write_bytes(b"\x00" * 0x1000)
    plan = rawaddr.prepare("USER", "0x0ffff000", "0x1000", str(src), write=True,
                           disk_size=0x10000000)
    assert plan["size"] == 0x1000


def test_user_read_past_disk_end_rejected(tmp_path):
    """读取同样拦：越界读会拿到固件返回的任意内容，写进文件就是坏备份。"""
    with pytest.raises(ValueError) as e:
        rawaddr.prepare("USER", "0x0", "0x2000", str(tmp_path / "o.bin"),
                        write=False, disk_size=0x1000)
    assert "越界" in str(e.value)


def test_user_bounds_skipped_when_disk_size_unknown(tmp_path):
    """盘容量未知（未读分区表）时不误拦，交由引擎报错。"""
    plan = rawaddr.prepare("USER", "0x0", "0x1000", str(tmp_path / "o.bin"),
                           write=False, disk_size=0)
    assert plan["size"] == 0x1000


def test_boot_region_uses_region_size_not_disk_size(tmp_path):
    """boot1/boot2 是独立硬件区，start 相对该区起点，不该按整盘容量判断。"""
    src = tmp_path / "pl.bin"
    src.write_bytes(b"\x00" * 0x1000)
    plan = rawaddr.prepare("BOOT_1", "0x0", "0x1000", str(src), write=True,
                           region_size=0x100000, disk_size=0x100)
    assert plan["parttype"] == "boot1"
