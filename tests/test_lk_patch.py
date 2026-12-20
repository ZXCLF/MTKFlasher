# -*- coding: utf-8 -*-
"""lk_patch 的离线单测。

覆盖：AArch64 解码器（用真实指令编码做断言）、MTK 容器定位、输出命名、
process_file 的失败分支，以及设置 MTKFLASHER_LK 时的真实镜像端到端。

这里最该守住的是解码器：错一位，`mov wN,#0` 就会被写到错误的指令上，直接
改坏 bootloader。所以断言用的是 ARM 架构里已知的编码，而不是拿实现反推。

真实镜像用环境变量 MTKFLASHER_LK 指向一份 lk.img；未设置时相关用例跳过
（10MB 的二进制不入库）。
"""
import os
import shutil
import struct

import pytest

import lk_patch
# 解码器是内部实现（包的公开面只导出 process_file 等），所以直接测实现模块，
# 不为测试去扩大 __init__ 的 API。
from lk_patch import lk_universal_patch as lk

LK_ENV = os.environ.get("MTKFLASHER_LK", "")
needs_lk = pytest.mark.skipif(
    not os.path.isfile(LK_ENV),
    reason="未设置 MTKFLASHER_LK 或该文件不存在")


def test_package_exports_public_api():
    """界面/命令行依赖的公开面必须能从包名直接拿到。"""
    for name in ("process_file", "run_batch", "find_partition", "make_out_name",
                 "PR_OK", "PR_ALREADY", "PR_FAIL", "PR_SKIP", "MTK_MAGIC"):
        assert getattr(lk_patch, name) is not None, name
    assert lk_patch.process_file is lk.process_file


# ---------------- 分支分类 ----------------

def test_branch_classifiers():
    assert lk.is_bl(0x94000004)          # bl +0x10
    assert not lk.is_bl(0x14000004)      # b 不是 bl
    assert lk.is_b(0x14000004)
    assert not lk.is_b(0x94000004)
    assert lk.is_bcond(0x54000080)       # b.eq +0x10
    # bit4 置位是 bc.cond 形式，不是普通条件跳转
    assert not lk.is_bcond(0x54000090)


# ---------------- 函数序言 / 栈帧 ----------------

def test_stp_x29x30_pre_decodes_stack_adjust():
    # stp x29, x30, [sp, #-0x10]! —— AArch64 最常见的函数序言
    assert lk.dec_stp_x29x30_pre(0xA9BF7BFD) == (-16,)
    # 寄存器对不是 x29/x30 时必须拒绝，否则会把普通 stp 当成序言
    assert lk.dec_stp_x29x30_pre(0xA9BF7BFD ^ 0x1F) is None


def test_sub_sp_imm_decodes_immediate():
    # sub sp, sp, #0x10
    assert lk.dec_sub_sp_imm(0xD10043FF) == (16,)
    # sub sp, sp, #0 —— imm12 为 0 仍是合法的栈调整
    assert lk.dec_sub_sp_imm(0xD10003FF) == (0,)
    # 目标寄存器不是 sp（31）时必须拒绝
    assert lk.dec_sub_sp_imm(0xD10043FF ^ 0x1F) is None


# ---------------- 比较 / 立即数 ----------------

def test_cmp_w_imm_extracts_register_and_immediate():
    # cmp w8, #3
    assert lk.dec_cmp_w_imm(0x71000D1F) == (8, 3)
    # rd 不是 31（wzr）就不是 cmp
    assert lk.dec_cmp_w_imm(0x71000D00) is None


def test_mov_w_imm_and_movk_are_distinguished():
    # mov w8, #1
    assert lk.dec_mov_w_imm(0x52800028) == (8, 1)
    # movk w8, #1 不能被当成 mov
    assert lk.dec_mov_w_imm(0x72800028) is None
    assert lk.dec_movk_w(0x72800028) == (8, 1)


def test_csel_x_eq_requires_eq_condition():
    # csel x0, x1, x2, eq
    assert lk.dec_csel_x_eq(0x9A820020) == (0, 1, 2, 1)
    # 同一编码但条件是 ne（cond=1）必须拒绝
    assert lk.dec_csel_x_eq(0x9A821020) is None


def test_and_w0_w0_imm_requires_rd_rn_zero():
    assert lk.is_and_w0_w0_imm(0x12000000)       # and w0, w0, #0
    assert not lk.is_and_w0_w0_imm(0x12000020)   # and w0, w1, #0


def test_ldr_w_imm_returns_fields():
    # ldr w2, [x1, #8] —— imm12 是未缩放的原始字段（2 表示 8 字节）
    assert lk.dec_ldr_w_imm(0xB9400822) == (2, 1, 2)
    assert lk.dec_ldr_w_imm(0xB9000822) is None   # str 不是 ldr


def test_adrp_and_paciasp():
    assert lk.dec_adrp_rd(0x90000005) == (5,)
    assert lk.dec_adrp_rd(0x91000005) is None     # add 不是 adrp
    assert lk.is_pacia(0xD503233F)


# ---------------- 小工具 ----------------

def test_numeric_helpers():
    assert lk.to_i32(0xFFFFFFFF) == -1
    assert lk.to_i32(0x7FFFFFFF) == 0x7FFFFFFF
    assert lk.shl32(1, 12) == 0x1000
    assert lk.shl32(1, 32) == 1                  # 移位按 32 位环绕
    assert lk.sext(0x7F, 7) == -1
    assert lk.hex0(0) == "0"
    assert lk.hex0(0x100) == "0x100"
    assert lk.pad16("abc").startswith("abc")


def test_make_out_name_keeps_extension():
    assert lk.make_out_name("lk.img") == "lk_patched.img"
    assert lk.make_out_name("/a/b/lk.img") == "/a/b/lk_patched.img"
    assert lk.make_out_name("lk") == "lk_patched"
    # 目录名里带点、文件名没扩展名时，不能把目录点当成扩展名
    assert lk.make_out_name("dir.v2/lk") == "dir.v2/lk_patched"


# ---------------- MTK 容器定位 ----------------

def _container(entries, total):
    """按 MTK 分区头布局合成一张镜像：magic + 名字 + 长度 + 头长度。"""
    img = bytearray(total)
    for name, off, size in entries:
        struct.pack_into("<I", img, off, lk.MTK_MAGIC)
        struct.pack_into("<I", img, off + 4, size & 0xFFFFFFFF)
        struct.pack_into("<I", img, off + 0x48, size >> 32)
        struct.pack_into("<I", img, off + 0x34, 0x200)
        raw = name.encode("utf-8")
        img[off + 8:off + 8 + len(raw)] = raw
    return img


def test_find_partition_locates_lk_and_bl2():
    img = _container([("lk", 0x0, 0xE00), ("bl2_ext", 0x1000, 0xC00)], 0x2000)
    assert lk.find_partition(img, "lk") == (0x200, 0xE00)
    assert lk.find_partition(img, "bl2_ext") == (0x1200, 0xC00)


def test_find_partition_rejects_wrong_name_and_bad_size():
    img = _container([("lk", 0x0, 0xE00)], 0x2000)
    assert lk.find_partition(img, "boot") is None          # 名字不匹配
    # 长度超过镜像剩余空间：容器不完整，不能当成有效分区
    img2 = _container([("lk", 0x0, 0x5000)], 0x2000)
    assert lk.find_partition(img2, "lk") is None


def test_find_partition_returns_none_on_short_image():
    assert lk.find_partition(bytearray(0x100), "lk") is None


def test_find_partition_finds_container_not_at_zero():
    # 真实镜像里 lk 容器不一定从 0 开始，扫描要能往后找
    img = _container([("lk", 0x400, 0x800)], 0x2000)
    assert lk.find_partition(img, "lk") == (0x600, 0x800)


# ---------------- process_file 的失败分支 ----------------

def test_process_file_missing_input(tmp_path):
    missing = str(tmp_path / "nope.img")
    assert lk.process_file(missing, 15) == (1, 0, 0, 0, 0)
    assert not os.path.exists(lk.make_out_name(missing))


def test_process_file_unsupported_image_writes_nothing(tmp_path):
    # 全 0 的镜像里没有任何可修补结构：必须报"未命中"，且不落盘
    junk = tmp_path / "junk.img"
    junk.write_bytes(b"\x00" * 4096)
    rc, ok, _already, _skip, _fail = lk.process_file(str(junk), 15)
    assert rc == 1 and ok == 0
    assert not os.path.exists(lk.make_out_name(str(junk)))


def test_process_file_reports_stats(tmp_path):
    junk = tmp_path / "junk.img"
    junk.write_bytes(b"\x00" * 4096)
    stats = []
    lk.process_file(str(junk), 15, write=False, stats_out=stats)
    assert stats, "stats_out 必须拿到命中明细，否则页面只能去解析 stdout"
    for name, desc, at, result in stats:
        assert isinstance(name, str) and isinstance(desc, str)
        assert result in (lk.PR_OK, lk.PR_ALREADY, lk.PR_FAIL, lk.PR_SKIP)


# ---------------- 真实镜像端到端 ----------------

@needs_lk
def test_real_image_dry_run_writes_nothing(tmp_path):
    src = str(tmp_path / "lk.img")
    shutil.copy(LK_ENV, src)
    stats = []
    rc, ok, _already, _skip, _fail = lk.process_file(
        src, 15, write=False, stats_out=stats)
    assert rc == 0 and ok > 0 and stats
    assert not os.path.exists(lk.make_out_name(src)), "dry-run 不能写文件"


@needs_lk
def test_real_image_patch_then_idempotent(tmp_path):
    src = str(tmp_path / "lk.img")
    shutil.copy(LK_ENV, src)
    before = os.path.getsize(src)

    rc, ok, _a, _s, _f = lk.process_file(src, 15)
    out = lk.make_out_name(src)
    assert rc == 0 and ok > 0
    assert os.path.getsize(out) == before, "修补只改指令，不能改变镜像长度"

    # 对产物再跑：应识别为"已存在"，不重复修补，也不再产出新文件
    stats = []
    rc2, ok2, already2, _s2, _f2 = lk.process_file(
        out, 15, write=False, stats_out=stats)
    assert ok2 == 0 and already2 > 0
    assert rc2 == 1, "无新修补时 rc=1（页面靠 ok/already 区分，不看 rc）"
