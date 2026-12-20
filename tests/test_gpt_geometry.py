# -*- coding: utf-8 -*-
"""mtk_gpt 的几何一致性校验。

这些用例守住的是"镜像 CRC 合法但表本身不可用"这一类故障——它们不会让生成
失败，只会让设备读到一张错表，是最难排查的一种。每条对应一个已知能产出坏
镜像的路径：

    表项压进保留区 / 分区越出 last_usable / 磁盘容不下 GPT 自身 /
    PGPT 镜像大于保留区 / SGPT 镜像与保留区尺寸不一致 /
    --partitions 绕过布局校验 / 备份表项落盘位置与 entries_lba 不一致
"""
import argparse

import pytest

from mtk_gpt import cli, gpt
from mtk_gpt.gpt import assemble_images, build_entries_table, generate_gpt_images
from mtk_gpt.scatter import ResolvedPartition, validate_layout

SS = 512
TOTAL_LBA = 0x80000          # 256 MB
DISK = TOTAL_LBA * SS


def _parts():
    return [ResolvedPartition("boot", 2048, 4095, 0),
            ResolvedPartition("system", 4096, 8191, 1)]


def _entries(parts=None, n=128):
    return build_entries_table(parts or _parts(), n)


def _fld(img, off, ss=SS):
    import struct
    return struct.unpack_from("<Q", img, ss + off)[0]


# ---------------- 正常几何：自洽 ----------------

def test_default_images_are_self_consistent():
    # 没有 scatter 保留区信息时，镜像尺寸按 GPT 自身开销推导：主表镜像必须
    # 正好铺满 first_usable，不能越过它（旧实现固定 0x8000，会覆盖第一个分区）。
    import struct
    pgpt, sgpt = generate_gpt_images(_parts(), DISK, SS)
    first_usable = _fld(pgpt, 40)
    assert len(pgpt) == first_usable * SS
    # 备份侧：33 扇区 = 32 扇区表项 + 1 扇区头，头紧贴盘尾
    assert len(sgpt) == 33 * SS
    assert struct.unpack_from("<Q", sgpt, len(sgpt) - SS + 72)[0] == TOTAL_LBA - 33


def test_backup_header_lands_on_alt_lba():
    # 备份头必须正好在盘尾前一个扇区，且头里的 entries_lba 指到表项真正落盘的位置。
    # 表项在镜像偏移 0，所以 entries_lba 必须等于镜像起始 LBA。
    pgpt, sgpt = assemble_images(_entries(), DISK, SS,
                                 pgpt_region_lba=64, sgpt_region_lba=256)
    alt_lba = _fld(pgpt, 32)
    img_start_lba = TOTAL_LBA - len(sgpt) // SS
    import struct
    header_off = len(sgpt) - SS
    assert struct.unpack_from("<Q", sgpt, header_off + 72)[0] == img_start_lba
    assert struct.unpack_from("<Q", sgpt, header_off + 24)[0] == alt_lba
    assert len(sgpt) == 256 * SS


# ---------------- 拒绝坏布局 ----------------

def test_rejects_partition_overlapping_backup_gpt():
    # 分区压住备份表项区：设备会读到一张指向保留区的表
    parts = [ResolvedPartition("seccfg", TOTAL_LBA - 10, TOTAL_LBA - 1, 0)]
    with pytest.raises(ValueError, match="可用区间"):
        generate_gpt_images(parts, DISK, SS)


def test_rejects_partition_inside_entries_table():
    # 分区落在表项数组里（first_usable 之前）
    parts = [ResolvedPartition("boot", 2, 40, 0)]
    with pytest.raises(ValueError, match="可用区间"):
        generate_gpt_images(parts, DISK, SS)


def test_rejects_disk_smaller_than_gpt_overhead():
    parts = [ResolvedPartition("boot", 0x100, 0x1FF, 0)]
    with pytest.raises(ValueError, match="不足以容纳 GPT 自身"):
        generate_gpt_images(parts, 20 * SS, SS)


def test_rejects_pgpt_region_too_small_for_entries():
    # scatter 的 pgpt 区小于 2 + 表项扇区数：表项会压进第一个可用扇区
    with pytest.raises(ValueError, match="容不下"):
        generate_gpt_images(_parts(), DISK, SS, pgpt_region_lba=10)


def test_rejects_sgpt_region_inconsistent_with_image_size():
    # 显式指定镜像尺寸时，必须与 scatter 的 sgpt 区一致，否则 entries_lba 错位
    with pytest.raises(ValueError, match="不一致"):
        generate_gpt_images(_parts(), DISK, SS, image_block_bytes=0x8000,
                            sgpt_region_lba=256)


def test_disabled_partitions_beyond_disk_are_allowed():
    # --exclude 的契约：把分区挪到盘外以停用，几何校验必须放行
    parts = _parts() + [ResolvedPartition("gz_a", TOTAL_LBA, TOTAL_LBA + 100, 2)]
    pgpt, _sgpt = generate_gpt_images(parts, DISK, SS)
    assert len(pgpt) > 0


# ---------------- --partitions 也要过布局校验 ----------------

def test_partitions_file_overlap_is_rejected(tmp_path):
    # --partitions 不经过 resolve_layout，重叠/越界条目曾被原样打包进镜像
    f = tmp_path / "pt.txt"
    f.write_text("a 2048 4095\nb 3000 5000\n")
    args = argparse.Namespace(partitions=str(f), disk_size=str(DISK),
                              sector_size=SS, storage="ufs")
    with pytest.raises(ValueError, match="重叠"):
        cli._resolve_from_source(args)


def test_partitions_file_past_disk_end_is_rejected(tmp_path):
    f = tmp_path / "pt.txt"
    f.write_text("a 2048 %d\n" % (TOTAL_LBA + 10))
    args = argparse.Namespace(partitions=str(f), disk_size=str(DISK),
                              sector_size=SS, storage="ufs")
    with pytest.raises(ValueError, match="越界"):
        cli._resolve_from_source(args)


def test_partitions_file_ok_returns_layout(tmp_path):
    f = tmp_path / "pt.txt"
    f.write_text("a 2048 4095\nb 4096 8191\n")
    args = argparse.Namespace(partitions=str(f), disk_size=str(DISK),
                              sector_size=SS, storage="ufs")
    resolved, pgpt_lba, sgpt_lba = cli._resolve_from_source(args)
    assert [r.name for r in resolved] == ["a", "b"]
    assert pgpt_lba is None and sgpt_lba is None
    validate_layout(resolved, TOTAL_LBA)      # 幂等：不抛异常
