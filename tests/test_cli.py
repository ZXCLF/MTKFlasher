# -*- coding: utf-8 -*-
"""mtk_gpt.cli 的命令级测试 + read_existing_entries 的报错分支。

cli.py 之前只有 11% 覆盖率，而"能生成坏镜像"的几条路径恰好都在这里：
--partitions 绕过布局校验、--exclude 的分区停用语义、patch 的 GUID 继承、
to_scatter 重写用户 scatter。read_existing_entries 的报错分支则是"损坏 PGPT
的检测能力"本身——它没被测过，就等于不知道损坏的镜像会不会被放过去。
"""
import os
import shutil
import struct
import subprocess
import zlib

import pytest

from mtk_gpt import cli, gpt, read_existing_entries

SECTOR = 4096
DISK = 0x100000000          # 4GB

# 最小可用的 UFS scatter：pgpt/sgpt 定位 UFS_LU2 区段，userdata 供 to_scatter
# 当克隆源。所有分区显式给出 size，避免 NEEDRESIZE 参与推导。
SCATTER = """<?xml version="1.0" encoding="UTF-8"?>
<scatter>
{entries}
</scatter>
"""


def _pi(idx, name, addr, size, op="UPDATE", dl="true", fname="NONE"):
    return """  <partition_index name="SYS%d">
    <partition_name>%s</partition_name>
    <file_name>%s</file_name>
    <is_download>%s</is_download>
    <linear_start_addr>0x%X</linear_start_addr>
    <physical_start_addr>0x%X</physical_start_addr>
    <partition_size>0x%X</partition_size>
    <region>UFS_LU2</region>
    <storage>HW_STORAGE_UFS</storage>
    <operation_type>%s</operation_type>
    <is_reserved>false</is_reserved>
  </partition_index>""" % (idx, name, fname, dl, addr, addr, size, op)


@pytest.fixture
def scatter(tmp_path):
    entries = "\n".join([
        _pi(0, "pgpt", 0x0, 0x8000, op="INVISIBLE", dl="false"),
        _pi(1, "sgpt", 0xFFFF0000, 0x8000, op="INVISIBLE", dl="false"),
        _pi(2, "boot", 0x100000, 0x2000000, fname="boot.img"),
        _pi(3, "system", 0x2100000, 0x4000000, fname="system.img"),
        _pi(4, "userdata", 0x6100000, 0x1000000, fname="userdata.img"),
    ])
    p = tmp_path / "scatter.xml"
    p.write_text(SCATTER.format(entries=entries), encoding="utf-8")
    return str(p)


def _run(*argv):
    cli.main_argv(["mtk-gpt"] + [str(a) for a in argv])


def _generate(scatter, out):
    _run("generate", "--scatter", scatter, "--storage", "ufs",
         "--disk-size", DISK, "--sector-size", SECTOR, "-o", out)
    return out / "PGPT.img", out / "SGPT.img"


# ---------------- generate ----------------

def test_generate_writes_both_images(scatter, tmp_path):
    pgpt, sgpt = _generate(scatter, tmp_path / "out")
    assert pgpt.is_file() and sgpt.is_file()
    entries, hdr = read_existing_entries(str(pgpt), SECTOR)
    assert set(entries) == {"boot", "system", "userdata"}
    total_lba = struct.unpack_from("<Q", hdr, 32)[0] + 1
    assert total_lba == DISK // SECTOR


def test_exclude_parks_partition_beyond_disk(scatter, tmp_path):
    # --exclude 的契约：分区仍在表里，但 first_lba 落到盘外 => 不可寻址（停用）
    out = tmp_path / "out"
    _run("generate", "--scatter", scatter, "--storage", "ufs",
         "--disk-size", DISK, "--sector-size", SECTOR,
         "--exclude", "system", "-o", out)
    entries, _ = read_existing_entries(str(out / "PGPT.img"), SECTOR)
    assert entries["system"][1] >= DISK // SECTOR
    assert entries["boot"][1] < DISK // SECTOR


# ---------------- patch ----------------

def test_patch_preserves_unique_guids(scatter, tmp_path):
    src = tmp_path / "src"
    _generate(scatter, src)
    before, _ = read_existing_entries(str(src / "PGPT.img"), SECTOR)

    out = tmp_path / "patched"
    _run("patch", "--scatter", scatter, "--storage", "ufs",
         "--disk-size", DISK, "--sector-size", SECTOR,
         "--pgpt", src / "PGPT.img", "-o", out)
    after, _ = read_existing_entries(str(out / "PGPT.img"), SECTOR)

    for name in before:
        assert after[name][0] == before[name][0], name      # unique GUID 原样保留
        assert after[name][1:] == before[name][1:]          # 布局不变


def test_patch_no_longer_requires_sgpt(scatter, tmp_path):
    # --sgpt 曾是必填却从不读取；现在它是可选参数，SGPT 由新布局重建
    src = tmp_path / "src"
    _generate(scatter, src)
    out = tmp_path / "patched"
    _run("patch", "--scatter", scatter, "--storage", "ufs",
         "--disk-size", DISK, "--sector-size", SECTOR,
         "--pgpt", src / "PGPT.img", "-o", out)
    assert (out / "SGPT.img").is_file()


# ---------------- to-scatter ----------------

def test_to_scatter_roundtrip(scatter, tmp_path):
    src = tmp_path / "src"
    pgpt, _sgpt = _generate(scatter, src)
    out = tmp_path / "rebuilt"
    _run("to-scatter", "--scatter", scatter, "--storage", "ufs",
         "--pgpt", pgpt, "--sector-size", SECTOR, "-o", out)

    rebuilt = out / "scatter.xml"
    assert rebuilt.is_file()
    from mtk_gpt import parse_scatter, resolve_layout
    resolved = resolve_layout(parse_scatter(str(rebuilt), "ufs"), DISK, SECTOR)
    original, _ = read_existing_entries(str(pgpt), SECTOR)
    for r in resolved:
        if r.name in original:
            _g, first, last = original[r.name]
            assert (r.first_lba, r.last_lba) == (first, last), r.name


# ---------------- read_existing_entries 的报错分支 ----------------

def _rebuild_header(data, **kw):
    """按 kw 改写 PGPT 头并重算 header CRC（模拟各种损坏形态）。"""
    hdr = data[SECTOR:SECTOR + 92]
    fields = dict(
        my_lba=struct.unpack_from("<Q", hdr, 24)[0],
        alt_lba=struct.unpack_from("<Q", hdr, 32)[0],
        first_usable=struct.unpack_from("<Q", hdr, 40)[0],
        last_usable=struct.unpack_from("<Q", hdr, 48)[0],
        disk_guid=bytes(hdr[56:72]),
        entries_lba=struct.unpack_from("<Q", hdr, 72)[0],
        num_entries=struct.unpack_from("<I", hdr, 80)[0],
        entries_crc=struct.unpack_from("<I", hdr, 88)[0],
        sector_size=SECTOR,
    )
    fields.update(kw)
    data[SECTOR:SECTOR + 92] = gpt.build_gpt_header(**fields)
    return data


@pytest.fixture
def pgpt_bytes(scatter, tmp_path):
    pgpt, _sgpt = _generate(scatter, tmp_path / "src")
    return bytearray(pgpt.read_bytes())


@pytest.fixture
def write_pgpt(tmp_path):
    """把（可能损坏的）镜像落到磁盘，返回路径。"""
    def _w(data):
        p = tmp_path / "corrupt.img"
        p.write_bytes(bytes(data))
        return str(p)
    return _w


def test_read_rejects_truncated_image(pgpt_bytes, write_pgpt):
    with pytest.raises(ValueError, match="too small"):
        read_existing_entries(write_pgpt(pgpt_bytes[:10]), SECTOR)


def test_read_rejects_missing_signature(pgpt_bytes, write_pgpt):
    bad = bytearray(pgpt_bytes)
    bad[SECTOR:SECTOR + 8] = b"XXXXXXXX"
    with pytest.raises(ValueError, match="signature"):
        read_existing_entries(write_pgpt(bad), SECTOR)


def test_read_rejects_bad_header_size(pgpt_bytes, write_pgpt):
    bad = bytearray(pgpt_bytes)
    struct.pack_into("<I", bad, SECTOR + 12, 4)
    with pytest.raises(ValueError, match="header size"):
        read_existing_entries(write_pgpt(bad), SECTOR)


def test_read_rejects_header_crc_mismatch(pgpt_bytes, write_pgpt):
    bad = bytearray(pgpt_bytes)
    bad[SECTOR + 40] ^= 0xFF          # 改 first_usable 的一个字节，不动 CRC
    with pytest.raises(ValueError, match="header CRC"):
        read_existing_entries(write_pgpt(bad), SECTOR)


def test_read_rejects_zero_entries_lba(pgpt_bytes, write_pgpt):
    bad = _rebuild_header(bytearray(pgpt_bytes), entries_lba=0)
    with pytest.raises(ValueError, match="entries LBA"):
        read_existing_entries(write_pgpt(bad), SECTOR)


def test_read_rejects_unsupported_entry_size(pgpt_bytes, write_pgpt):
    # build_gpt_header 固定写 128；直接改字段并重算 CRC
    bad = _rebuild_header(bytearray(pgpt_bytes))
    struct.pack_into("<I", bad, SECTOR + 84, 256)
    hdr = bytearray(bad[SECTOR:SECTOR + 92])
    hdr[16:20] = b"\x00" * 4
    struct.pack_into("<I", bad, SECTOR + 16, zlib.crc32(bytes(hdr)) & 0xFFFFFFFF)
    with pytest.raises(ValueError, match="entry size"):
        read_existing_entries(write_pgpt(bad), SECTOR)


def test_read_rejects_entries_crc_mismatch(pgpt_bytes, write_pgpt):
    bad = bytearray(pgpt_bytes)
    bad[2 * SECTOR + 16] ^= 0xFF      # 表项区一个字节，表项 CRC 失配
    with pytest.raises(ValueError, match="entries CRC"):
        read_existing_entries(write_pgpt(bad), SECTOR)



# ---------------- 第三方校验：生成的镜像必须能被外部工具读懂 ----------------
# 只做自家 writer↔reader 的 round-trip 是不够的：两边共享同一个误解时测试仍全绿。
# 把 PGPT/SGPT 按真实几何摆进一张稀疏盘，交给 util-linux 的 fdisk 解析。

def _util_linux_fdisk():
    """返回 util-linux 的 fdisk；否则 None。

    不能只判断 shutil.which("fdisk")：macOS 的 /usr/sbin/fdisk 是 BSD 版，
    只认 MBR、没有 -l 和 -b；busybox 的 fdisk 同样是精简版。它们都"存在"，
    但解析不了 GPT，会让本用例失败而不是跳过。
    """
    path = shutil.which("fdisk")
    if not path:
        return None
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True,
                             timeout=10, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    if "util-linux" not in (out.stdout + out.stderr).lower():
        return None
    return path


def test_generated_images_are_readable_by_fdisk(scatter, tmp_path):
    fdisk = _util_linux_fdisk()
    if not fdisk:
        pytest.skip("需要 util-linux 的 fdisk（Windows/macOS/busybox 上没有），跳过第三方校验")

    pgpt, sgpt = _generate(scatter, tmp_path / "out")
    p, s = pgpt.read_bytes(), sgpt.read_bytes()
    img = tmp_path / "disk.img"
    with open(img, "wb") as f:
        f.truncate(DISK)                 # 稀疏文件，不实际占 4GB
        f.seek(0)
        f.write(p)
        f.seek(DISK - len(s))
        f.write(s)

    r = subprocess.run([fdisk, "-b", str(SECTOR), "-l", str(img)],
                       capture_output=True, text=True,
                       env={**os.environ, "LC_ALL": "C"})
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert "gpt" in out.lower()          # 被识别为 GPT，而不是退回 MBR
    assert "GPT PMBR size mismatch" not in out
    # 分区起点来自 scatter：boot 256、system 8448
    assert "256" in out and "8448" in out


# ---------------- fdisk 探针本身的测试 ----------------
# 探针判断错会静默变成"测试跳过"，所以它自己也要被测：伪造一个非 util-linux 的
# fdisk（模拟 macOS 的 BSD 版），必须被拒绝。

def _fake_fdisk(tmp_path, output):
    p = tmp_path / "fdisk"
    p.write_text("#!/bin/sh\necho '%s'\n" % output)
    p.chmod(0o755)
    return str(p)


@pytest.mark.skipif(os.name == "nt", reason="伪造 fdisk 用 shell 脚本，仅 POSIX")
def test_fdisk_gate_rejects_bsd_fdisk(tmp_path, monkeypatch):
    fake = _fake_fdisk(tmp_path, "fdisk: illegal option -- -")
    monkeypatch.setattr(shutil, "which", lambda _n: fake)
    assert _util_linux_fdisk() is None


@pytest.mark.skipif(os.name == "nt", reason="伪造 fdisk 用 shell 脚本，仅 POSIX")
def test_fdisk_gate_accepts_util_linux(tmp_path, monkeypatch):
    fake = _fake_fdisk(tmp_path, "fdisk from util-linux 2.42.4")
    monkeypatch.setattr(shutil, "which", lambda _n: fake)
    assert _util_linux_fdisk() == fake


def test_fdisk_gate_returns_none_when_absent(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _n: None)
    assert _util_linux_fdisk() is None
