# -*- coding: utf-8 -*-
"""mtk_gpt.gpt 的纯逻辑单测。

覆盖：PGPT/SGPT 构建的结构正确性（签名/CRC/表项）、read_existing_entries 的
round-trip、以及表项名截断与槽位不足等边界。gpt.py 不碰设备、不碰 Qt。
出错代价高（GPT 写错 = 设备无法启动），故重点验证结构不变量与 round-trip。
"""
import struct
import zlib

import pytest

from mtk_gpt import gpt
from mtk_gpt.scatter import ResolvedPartition


SECTOR = 0x200
DISK = 0x10000000          # 256MB 测试盘
NUM_ENTRIES = 128


def _parts(*names):
    """构造一组合法的 ResolvedPartition（LBA 从 0x1000 起顺序排列）。"""
    parts = []
    lba = 0x1000
    for i, n in enumerate(names):
        parts.append(ResolvedPartition(name=n, first_lba=lba,
                                       last_lba=lba + 0x100, guid_index=i))
        lba += 0x101
    return parts


# ---------------- 头部与签名 ----------------

def test_pgpt_has_efi_signature():
    pgpt, _ = gpt.generate_gpt_images(_parts("boot_a"), DISK, SECTOR)
    # MBR 占 sector0，头在 sector1
    assert pgpt[SECTOR:SECTOR + 8] == gpt.GPT_SIGNATURE


def test_header_crc_is_consistent():
    parts = _parts("boot_a", "boot_b")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    hdr = pgpt[SECTOR:SECTOR + gpt.GPT_HEADER_SIZE]
    stored_crc = struct.unpack_from("<I", hdr, 16)[0]
    zeroed = bytearray(hdr)
    zeroed[16:20] = b"\x00\x00\x00\x00"
    assert zlib.crc32(bytes(zeroed[:gpt.GPT_HEADER_SIZE])) & 0xFFFFFFFF == stored_crc


def test_entries_crc_matches_table():
    parts = _parts("boot_a", "boot_b")
    table = gpt.build_entries_table(parts, NUM_ENTRIES)
    crc = zlib.crc32(table) & 0xFFFFFFFF
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    hdr = pgpt[SECTOR:SECTOR + gpt.GPT_HEADER_SIZE]
    assert struct.unpack_from("<I", hdr, 88)[0] == crc


# ---------------- 表项内容 ----------------

def test_entry_name_roundtrips():
    parts = _parts("boot_a", "system")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    # 直接从 PGPT 的 entries 区读第一项名字
    entries_off = 2 * SECTOR
    name = pgpt[entries_off + 56:entries_off + 56 + 72].decode("utf-16-le").rstrip("\x00")
    assert name == "boot_a"


def test_entry_lba_roundtrips():
    parts = _parts("boot_a")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    entries_off = 2 * SECTOR
    first, last = struct.unpack_from("<QQ", pgpt, entries_off + 32)
    assert first == parts[0].first_lba
    assert last == parts[0].last_lba


def test_entry_name_truncated_to_72_bytes():
    long_name = "A" * 100          # 超过 36 字符(72 字节 UTF-16)
    table = gpt.build_entries_table(_parts(long_name), NUM_ENTRIES)
    name_field = table[56:56 + 72]
    # 只保留前 72 字节，且不报错
    assert len(name_field) == 72
    assert name_field.decode("utf-16-le").rstrip("\x00").startswith("A" * 36)


def test_entry_slots_overflow_raises():
    parts = _parts(*[f"p{i}" for i in range(NUM_ENTRIES + 1)])
    with pytest.raises(ValueError, match="entry slots"):
        gpt.build_entries_table(parts, NUM_ENTRIES)


def test_sgpt_rejects_entries_too_big_for_header_slot():
    # 备份 GPT 的表项必须紧贴在盘尾头之前（header_slot = 镜像尺寸 - 扇区）。
    # 表项字节数超过该槽位时，旧实现用 sgpt[:header_slot] 静默截断：生成的
    # SGPT 表项只剩一半，而头里的 entries CRC 指向被截断的数据，读回即
    # "No 'EFI PART' signature"。必须拒绝而不是产出坏镜像。
    #
    # 默认尺寸按保留区推导，表项正好占满保留区；这里把 scatter 的 sgpt 区
    # 设得装不下表项，走的是同一个拒绝分支。
    parts = [ResolvedPartition(name="p%03d" % i, first_lba=0x1000 + i * 8,
                               last_lba=0x1000 + i * 8 + 3, guid_index=i)
             for i in range(512)]
    with pytest.raises(ValueError, match="does not fit"):
        gpt.generate_gpt_images(parts, DISK, 4096, num_entries=512,
                                pgpt_region_lba=64, sgpt_region_lba=10)


def test_explicit_image_size_too_small_for_entries_is_rejected():
    # 显式指定 image_block_bytes 时不再按保留区推导：装不下表项必须拒绝，
    # 不能产出比保留区还大的镜像（刷写会覆盖第一个分区）。
    parts = [ResolvedPartition(name="p%03d" % i, first_lba=0x1000 + i * 8,
                               last_lba=0x1000 + i * 8 + 3, guid_index=i)
             for i in range(512)]
    with pytest.raises(ValueError, match="超过可用镜像尺寸"):
        gpt.generate_gpt_images(parts, DISK, 4096, num_entries=512,
                                image_block_bytes=0x8000)


def test_large_entries_table_fits_default_sized_images():
    # 512 个表项 = 16 扇区(4096B)。默认按保留区推导尺寸后，主/备镜像都装得下，
    # 表项不再被截断：备份头正好落在盘尾前一个扇区。
    parts = [ResolvedPartition(name="p%03d" % i, first_lba=0x1000 + i * 8,
                               last_lba=0x1000 + i * 8 + 3, guid_index=i)
             for i in range(512)]
    pgpt, sgpt = gpt.generate_gpt_images(parts, DISK, 4096, num_entries=512)
    assert len(sgpt) == 17 * 4096          # 16 扇区表项 + 1 扇区备份头
    assert sgpt[-4096:-4096 + 8] == gpt.GPT_SIGNATURE


# ---------------- read_existing_entries round-trip ----------------

def test_read_existing_entries_roundtrip(tmp_path):
    parts = _parts("boot_a", "system", "userdata")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    img = tmp_path / "PGPT.img"
    img.write_bytes(pgpt)

    result, hdr = gpt.read_existing_entries(str(img), SECTOR)
    assert set(result) == {"boot_a", "system", "userdata"}
    for p in parts:
        guid, first, last = result[p.name]
        assert first == p.first_lba
        assert last == p.last_lba
        assert guid == gpt.mtk_unique_guid(p.guid_index)


def test_read_existing_entries_skips_empty_slots(tmp_path):
    # 只放 1 个分区，其余 127 个槽位为空，读取时应跳过空槽
    parts = _parts("only")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    img = tmp_path / "PGPT.img"
    img.write_bytes(pgpt)
    result, _ = gpt.read_existing_entries(str(img), SECTOR)
    assert list(result) == ["only"]


def test_read_existing_entries_bad_signature_raises(tmp_path):
    bad = tmp_path / "bad.img"
    bad.write_bytes(b"\x00" * (4 * SECTOR))     # 全零，无 EFI PART 签名
    with pytest.raises(ValueError, match="signature"):
        gpt.read_existing_entries(str(bad), SECTOR)


def test_read_existing_entries_rejects_bad_header_crc(tmp_path):
    pgpt, _ = gpt.generate_gpt_images(_parts("boot_a"), DISK, SECTOR)
    data = bytearray(pgpt)
    data[SECTOR + 20] ^= 0xFF                    # 改 header reserved 字节
    img = tmp_path / "bad_crc.img"
    img.write_bytes(data)

    with pytest.raises(ValueError, match="header CRC"):
        gpt.read_existing_entries(str(img), SECTOR)


def test_read_existing_entries_rejects_absurd_entry_count(tmp_path):
    pgpt, _ = gpt.generate_gpt_images(_parts("boot_a"), DISK, SECTOR)
    data = bytearray(pgpt)
    struct.pack_into("<I", data, SECTOR + 80, 0xFFFFFFFF)
    hdr = bytearray(data[SECTOR:SECTOR + gpt.GPT_HEADER_SIZE])
    hdr[16:20] = b"\x00" * 4
    struct.pack_into("<I", data, SECTOR + 16,
                     zlib.crc32(bytes(hdr)) & 0xFFFFFFFF)
    img = tmp_path / "huge_entries.img"
    img.write_bytes(data)

    with pytest.raises(ValueError, match="entry count"):
        gpt.read_existing_entries(str(img), SECTOR)


def test_read_existing_entries_rejects_truncated_entries(tmp_path):
    pgpt, _ = gpt.generate_gpt_images(_parts("boot_a"), DISK, SECTOR)
    img = tmp_path / "truncated.img"
    img.write_bytes(pgpt[:SECTOR + gpt.GPT_HEADER_SIZE])

    with pytest.raises(ValueError, match="truncated"):
        gpt.read_existing_entries(str(img), SECTOR)


# ---------------- protective MBR ----------------

def test_protective_mbr_boot_signature():
    mbr = gpt.build_protective_mbr(DISK // SECTOR, SECTOR)
    assert mbr[0x1FE:0x1FE + 2] == b"\x55\xaa"


def test_pgpt_starts_with_protective_mbr():
    pgpt, _ = gpt.generate_gpt_images(_parts("boot_a"), DISK, SECTOR)
    assert pgpt[0:SECTOR] == gpt.build_protective_mbr(DISK // SECTOR, SECTOR)


# ---------------- parse_size：GiB/GB 单位语义 ----------------
# GPT 页默认不再预填容量：离线生成时若把 512GB 当 512GiB 用，总扇区数差 7%。

def test_parse_size_binary_units():
    from mtk_gpt.cli import parse_size
    assert parse_size("1GiB") == 1024 ** 3
    assert parse_size("512GiB") == 512 * 1024 ** 3


def test_parse_size_decimal_units():
    from mtk_gpt.cli import parse_size
    assert parse_size("1GB") == 1000 ** 3
    assert parse_size("512GB") == 512 * 1000 ** 3


def test_parse_size_raw_bytes():
    from mtk_gpt.cli import parse_size
    assert parse_size("549755813888") == 549755813888
