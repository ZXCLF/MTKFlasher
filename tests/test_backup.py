# -*- coding: utf-8 -*-
"""ui.backup 的单测。

覆盖：分区语义分类（group/critical/factory_reset/槽位归一）、safe_filename、
active_slot_from_misc（用真实 misc.bin）、preloader raw 命名、verify_backup 与
match_target 的校验分支。backup.py 不碰设备、不碰 Qt（除 restore 落盘）。
分类错 = 危险分区被默认勾选；校验错 = 恢复时覆盖校验失败仍执行。
"""
import os
import struct

import pytest

from ui import backup as bk

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
MISC = os.path.join(FIXTURES, "misc.bin")


# ---------------- 语义分组 group_of ----------------

@pytest.mark.parametrize("name,group", [
    ("nvram", "critical"), ("nvdata", "critical"), ("persist", "critical"),
    ("seccfg", "critical"), ("frp", "critical"), ("misc", "critical"),
    ("oplusreserve2", "critical"), ("otp", "critical"),
    ("boot_a", "boot"), ("vendor_boot_b", "boot"), ("lk", "boot"),
    ("preloader_a", "boot"),
    ("system", "system"), ("vendor", "system"), ("super", "system"),
    ("modem", "modem"), ("md1img", "modem"),
    ("userdata", "userdata"), ("cache", "userdata"),
    ("unknown_part", "other"),
])
def test_group_of(name, group):
    assert bk.group_of(name) == group


def test_group_of_slot_suffix_normalized():
    # _a/_b 槽后缀应归一化到基名再分组
    assert bk.group_of("nvram_a") == "critical"
    assert bk.group_of("boot_b") == "boot"


# ---------------- factory reset ----------------

@pytest.mark.parametrize("name", ["userdata", "userdata_b", "cache", "metadata"])
def test_is_factory_reset(name):
    assert bk.is_factory_reset(name)


def test_persist_not_factory_reset():
    # persist 在 MTK 上存基带/RF 持久数据，绝不当 userdata 处理
    assert not bk.is_factory_reset("persist")


# ---------------- safe_filename ----------------

def test_safe_filename_normal():
    assert bk.safe_filename("boot_a") == "boot_a.bin"


def test_safe_filename_replaces_illegal_chars():
    assert bk.safe_filename("oplusreserve1") == "oplusreserve1.bin"
    assert bk.safe_filename("a/b:c*d") == "a_b_c_d.bin"


def test_safe_filename_empty():
    assert bk.safe_filename("") == "partition.bin"


# ---------------- active_slot_from_misc（真实 misc.bin）----------------

def test_active_slot_from_real_misc():
    # 真机 MT6991 misc.bin @0x800 = "_a"
    slot = bk.active_slot_from_misc(MISC)
    assert slot in ("_a", "_b")


def test_active_slot_misc_a(tmp_path):
    misc = tmp_path / "misc.bin"
    misc.write_bytes(b"\x00" * 0x800 + b"_a")
    assert bk.active_slot_from_misc(str(misc)) == "_a"


def test_active_slot_misc_b(tmp_path):
    misc = tmp_path / "misc.bin"
    misc.write_bytes(b"\x00" * 0x800 + b"_b")
    assert bk.active_slot_from_misc(str(misc)) == "_b"


def test_active_slot_empty_returns_empty(tmp_path):
    misc = tmp_path / "misc.bin"
    misc.write_bytes(b"\x00" * 0x900)      # 全 0 = 无槽位信息
    assert bk.active_slot_from_misc(str(misc)) == ""


# ---------------- preloader raw 命名 ----------------

def test_is_preloader_raw():
    assert bk.is_preloader_raw("preloader_raw_boot1")
    assert not bk.is_preloader_raw("preloader_a")


def test_preloader_raw_boot():
    assert bk.preloader_raw_boot("preloader_raw_boot1") == "boot1"
    assert bk.preloader_raw_boot("preloader_a") == ""


def test_slot2boot_mapping():
    assert bk.SLOT2BOOT["_a"] == "boot1"
    assert bk.SLOT2BOOT["_b"] == "boot2"


# ---------------- resolve_preloader_boot：激活槽 / 手动跳过 ----------------

def test_resolve_boot_from_active_slot():
    assert bk.resolve_preloader_boot("_a", "") == ("boot1", "slot")
    assert bk.resolve_preloader_boot("_b", "") == ("boot2", "slot")


def test_resolve_boot_manual_skips_detection():
    assert bk.resolve_preloader_boot("", "boot2") == ("boot2", "manual")
    assert bk.resolve_preloader_boot(None, "boot1") == ("boot1", "manual")


def test_resolve_boot_manual_overrides_slot():
    assert bk.resolve_preloader_boot("_a", "boot2") == ("boot2", "manual")


def test_resolve_boot_requires_choice():
    assert bk.resolve_preloader_boot("", "") == ("", "")
    assert bk.resolve_preloader_boot(None, None) == ("", "")
    assert bk.resolve_preloader_boot("bad", "bogus") == ("", "")


# ---------------- sha256_file ----------------

def test_sha256_file(tmp_path):
    f = tmp_path / "x.bin"
    f.write_bytes(b"hello")
    import hashlib
    assert bk.sha256_file(str(f)) == hashlib.sha256(b"hello").hexdigest()


# ---------------- verify_backup ----------------

def _make_backup(tmp_path, sha256, size=None):
    """建一个备份目录：boot_a.bin 内容 b"hello" + manifest。"""
    data = b"hello"
    f = tmp_path / "boot_a.bin"
    f.write_bytes(data)
    import hashlib
    item = bk.BackupItem("boot_a", "boot_a.bin", len(data),
                         sha256 or hashlib.sha256(data).hexdigest())
    return bk.Manifest(items=[item]), tmp_path


def test_verify_backup_ok(tmp_path):
    manifest, directory = _make_backup(tmp_path, sha256=None)
    assert bk.verify_backup(manifest, directory) == []


def test_verify_backup_missing_file(tmp_path):
    manifest, _ = _make_backup(tmp_path, sha256=None)
    (tmp_path / "boot_a.bin").unlink()
    errors = bk.verify_backup(manifest, tmp_path)
    assert any("缺少文件" in e for e in errors)


def test_verify_backup_sha_mismatch(tmp_path):
    manifest, directory = _make_backup(tmp_path, sha256="deadbeef")
    errors = bk.verify_backup(manifest, directory)
    assert any("SHA256" in e for e in errors)


def test_verify_backup_size_mismatch(tmp_path):
    data = b"hello"
    (tmp_path / "boot_a.bin").write_bytes(data)
    import hashlib
    item = bk.BackupItem("boot_a", "boot_a.bin", len(data) + 5,
                         hashlib.sha256(data).hexdigest())
    manifest = bk.Manifest(items=[item])
    errors = bk.verify_backup(manifest, tmp_path)
    assert any("大小不一致" in e for e in errors)


def test_verify_backup_rejects_empty_image(tmp_path):
    """0 字节镜像必须拒绝。

    引擎读失败时 writedata 已建出空文件，manifest 记的正是"0 字节 + 空文件的
    SHA256"——校验自洽，但写回时 writeflash 会把长度补齐到 512，等于把分区
    头部清成 0（恢复 lk/boot/preloader 就是启动失败）。
    """
    import hashlib
    (tmp_path / "boot_a.bin").write_bytes(b"")
    item = bk.BackupItem("boot_a", "boot_a.bin", 0,
                         hashlib.sha256(b"").hexdigest())
    errors = bk.verify_backup(bk.Manifest(items=[item]), tmp_path)
    assert any("为空" in e for e in errors), errors


def test_verify_backup_missing_sha256(tmp_path):
    (tmp_path / "boot_a.bin").write_bytes(b"hello")
    manifest = bk.Manifest(items=[
        bk.BackupItem("boot_a", "boot_a.bin", 5, sha256="")])
    errors = bk.verify_backup(manifest, tmp_path)
    assert any("缺少 SHA256" in e for e in errors)


def test_preloader_region_size_from_meta():
    assert bk.preloader_region_size({"boot1_size": 0x100000}, "boot1") == 0x100000
    assert bk.preloader_region_size({"boot2_size": 0x200000}, "boot2") == 0x200000
    assert bk.preloader_region_size({}, "boot1") == 0
    assert bk.preloader_region_size({"boot1_size": "bad"}, "boot1") == 0


# ---------------- sgpt_offset：备份 GPT 的盘尾偏移 ----------------

def test_sgpt_offset_sits_at_disk_tail():
    # 1000 扇区 × 512B，表占 2 扇区 -> 偏移 = (1000-2)*512
    assert bk.sgpt_offset(1000, 2 * 512, 512) == (1000 - 2) * 512


def test_sgpt_offset_rounds_up_partial_sector():
    # 513 字节占 2 个 512B 扇区
    assert bk.sgpt_offset(1000, 513, 512) == (1000 - 2) * 512


def test_sgpt_offset_rejects_missing_or_bad_params():
    assert bk.sgpt_offset(0, 1024, 512) == 0
    assert bk.sgpt_offset(1000, 0, 512) == 0
    assert bk.sgpt_offset(1000, 1024, 0) == 0
    assert bk.sgpt_offset(None, None, None) == 0
    assert bk.sgpt_offset(2, 4 * 512, 512) == 0      # 盘比表还小


# ---------------- rebuild_sgpt_from_pgpt：区域大小必须随扇区大小变 ----------------
# 备份表项占 ceil(num_entries*entry_size/sec) 个扇区，备份头紧随其后。
# 旧实现把总长写死 33 扇区（= 512B 扇区下的值），4096B 扇区下多写 28 个扇区，
# 会把盘尾最后一批分区的数据覆盖成备份 GPT 表项 —— 恢复即丢数据。

@pytest.mark.parametrize("sector", [512, 4096])
def test_rebuild_sgpt_matches_the_generator(sector):
    """重建结果必须与 mtk_gpt 自己生成的 SGPT 逐字节一致。"""
    from mtk_gpt import gpt
    from mtk_gpt.scatter import ResolvedPartition

    total = 200000
    entries_sectors = -(-(128 * 128) // sector)
    parts = [ResolvedPartition("boot_a", 0x100, 0x200, 0)]
    pgpt, sgpt = gpt.generate_gpt_images(
        parts, total * sector, sector, num_entries=128,
        pgpt_region_lba=2 + entries_sectors,
        sgpt_region_lba=entries_sectors + 1)

    assert bk.rebuild_sgpt_from_pgpt(pgpt, total) == sgpt


def test_rebuild_sgpt_is_sector_sized_not_hardcoded_33():
    """4096B 扇区下必须是 5 个扇区（4 表项 + 1 头），不是 33。"""
    from mtk_gpt import gpt
    from mtk_gpt.scatter import ResolvedPartition

    sector = 4096
    total = 200000
    parts = [ResolvedPartition("boot_a", 0x100, 0x200, 0)]
    pgpt, _ = gpt.generate_gpt_images(
        parts, total * sector, sector, num_entries=128,
        pgpt_region_lba=6, sgpt_region_lba=5)

    out = bk.rebuild_sgpt_from_pgpt(pgpt, total)
    assert len(out) == 5 * sector
    assert bk.sgpt_offset(total, len(out), sector) // sector == total - 5
    # entry_lba 必须指向重建出的表项起点，否则设备读到的是空表
    assert struct.unpack_from("<Q", out, -sector + 72)[0] == total - 5


def test_rebuild_sgpt_rejects_disk_too_small():
    """设备实测总扇区数比备份 GPT 自身还小时拒绝，不能写出越界的镜像。"""
    from mtk_gpt import gpt
    from mtk_gpt.scatter import ResolvedPartition

    sector = 512
    parts = [ResolvedPartition("boot_a", 0x100, 0x150, 0)]
    pgpt, _ = gpt.generate_gpt_images(parts, 400 * sector, sector)
    with pytest.raises(bk.BackupError, match="容不下"):
        bk.rebuild_sgpt_from_pgpt(pgpt, 10)


def test_load_gpt_backup_roundtrip_and_corruption(tmp_path):
    from mtk_gpt import gpt
    from mtk_gpt.scatter import ResolvedPartition

    sector = 512
    disk = 0x10000000
    parts = [ResolvedPartition("boot_a", 0x1000, 0x1100, 0)]
    pgpt, sgpt = gpt.generate_gpt_images(parts, disk, sector)
    src_p = tmp_path / "PGPT.img"
    src_b = tmp_path / "SGPT.img"
    src_p.write_bytes(pgpt)
    src_b.write_bytes(sgpt)
    gpt_dir = tmp_path / "gpt"
    info = bk.save_gpt_backup(
        str(gpt_dir), str(src_p), str(src_b),
        {"sector_size": sector, "total_sectors": disk // sector, "disk_size": disk})
    assert bk.load_gpt_backup(str(gpt_dir))["primary_sha256"] == info["primary_sha256"]

    (gpt_dir / "primary.bin").write_bytes(b"corrupt")
    with pytest.raises(bk.BackupError, match="SHA256"):
        bk.load_gpt_backup(str(gpt_dir))


# ---------------- match_target ----------------

def _manifest_with(sector=512, total=1000, guid="AA-BB", model="MT6991"):
    return bk.Manifest(sector_size=sector, total_sectors=total,
                       disk_guid=guid, model=model)


def test_match_target_ok():
    assert bk.match_target(_manifest_with(), {"sector_size": 512,
                                              "total_sectors": 1000,
                                              "disk_guid": "aa-bb",
                                              "model": "mt6991"}) == []


def test_match_target_sector_mismatch():
    errors = bk.match_target(_manifest_with(sector=512),
                             {"sector_size": 4096})
    assert any("扇区" in e for e in errors)


def test_match_target_guid_allzero_skipped():
    # MTK 磁盘 GUID 恒为全 0，应跳过 GUID 校验而非误拒
    m = _manifest_with(guid="00000000-0000-0000-0000-000000000000")
    assert bk.match_target(m, {"disk_guid": "11111111-1111-1111-1111-111111111111"}) == []


def test_match_target_model_mismatch():
    errors = bk.match_target(_manifest_with(model="MT6991"), {"model": "MT6893"})
    assert any("机型" in e for e in errors)


def test_match_target_platform_mismatch():
    m = bk.Manifest(platform="MT6991")
    errors = bk.match_target(m, {"platform": "MT6893"})
    assert any("平台" in e for e in errors)


# ---------------- 写/擦危险分区（确认级别）----------------
# 这三条守住的是：分区表页单独写 nvram/persist/seccfg 时必须弹危险确认，
# 此前该页只维护引导链一份名单，一机一码分区漏了。

def test_danger_write_covers_boot_and_identity_partitions():
    for name in ("preloader", "boot", "lk", "vbmeta", "dtbo"):
        assert bk.danger_reason(name), name
    for name in ("nvram", "nvdata", "persist", "seccfg", "proinfo", "frp"):
        assert bk.danger_reason(name), name


def test_danger_reason_normalises_slot_suffix():
    # A/B 机型 GPT 上是 nvram_a / seccfg_b，必须命中基名
    assert bk.danger_reason("nvram_a")
    assert bk.danger_reason("SECCFG_B")
    assert bk.danger_reason("boot_a")


def test_danger_reason_empty_for_ordinary_partitions():
    for name in ("system", "vendor", "userdata", "", None):
        assert bk.danger_reason(name) == ""


# ---------------- firmware_danger_reason（flash 页口径）----------------
# 刷写页用它决定"固件包里这一项要不要默认勾选"：= danger_reason() 去掉引导链。

def test_firmware_boot_chain_is_subset_of_danger_write():
    # 引导链例外项必须都还在 DANGER_WRITE 里（单独写/擦仍要弹危险确认）
    assert bk.FIRMWARE_BOOT_CHAIN <= set(bk.DANGER_WRITE)


def test_firmware_danger_reason_excludes_boot_chain():
    for name in ("boot_a", "lk", "vbmeta", "dtbo", "md1img"):
        assert bk.danger_reason(name), name          # 单独写仍危险
        assert bk.firmware_danger_reason(name) == "", name


def test_firmware_danger_reason_keeps_identity_partitions():
    # 一机一码 / 基带射频 / 槽位结构：固件包版本覆盖即不可逆丢失
    for name in ("nvram", "nvdata_a", "persist", "seccfg", "frp", "proinfo",
                 "oplusreserve2", "misc", "flashinfo"):
        assert bk.firmware_danger_reason(name), name


# ---------------- safe_stem ----------------

def test_safe_stem_blocks_traversal():
    assert bk.safe_stem("../etc/passwd") == ".._etc_passwd"
    assert bk.safe_stem("..") == "partition"
    assert bk.safe_stem(".") == "partition"
    assert bk.safe_stem("") == "partition"
    assert bk.safe_stem("boot_a") == "boot_a"


def test_safe_filename_still_appends_bin():
    assert bk.safe_filename("boot_a") == "boot_a.bin"
    assert bk.safe_filename("a b") == "a_b.bin"


# ---------------- 磁盘 GUID 可比较性 ----------------
# MTK 设备磁盘 GUID 恒为 0。"能不能比"和"比不比得上"必须分开：前者决定要不要
# 让用户明确知情，后者决定拒还是放。混成一条会把原机备份误判成"不匹配"。

def test_guid_comparable_rejects_zero_and_empty():
    assert bk.guid_comparable("00000000-0000-0000-0000-000000000000") is False
    assert bk.guid_comparable("") is False
    assert bk.guid_comparable(None) is False


def test_guid_comparable_accepts_real_guid():
    assert bk.guid_comparable("11111111-2222-3333-4444-555555555555") is True
    assert bk.guid_comparable("00000000-0000-0000-0000-000000000001") is True


# ---------------- disk_guid_from_pgpt：必须与外部工具读出的值一致 ----------------
# GPT 的 GUID 是混合端序：前 3 字段小端，后 2 字段大端。Data4 是 clock_seq 的
# 高/低两字节，字符串形式就是书写顺序，不能再反转。曾把 Data4 反转，得到的
# 伪 GUID 与 fdisk / mtkclient / 本仓库生成器全部对不上。

@pytest.mark.parametrize("sector", [512, 4096])
@pytest.mark.parametrize("guid_str", [
    "11223344-5566-7788-99aa-bbccddeeff00",   # Data4 = 99aa，反转后能看出区别
    "00000000-0000-0000-0000-000000000001",
    "deadbeef-cafe-babe-1234-56789abcdef0",
])
def test_disk_guid_from_pgpt_matches_uuid_bytes_le(tmp_path, sector, guid_str):
    import uuid
    from mtk_gpt import gpt
    from mtk_gpt.scatter import ResolvedPartition

    guid = uuid.UUID(guid_str)
    entries_sectors = -(-(128 * 128) // sector)
    parts = [ResolvedPartition("boot_a", 0x100, 0x200, 0)]
    pgpt, _ = gpt.generate_gpt_images(
        parts, 200000 * sector, sector, num_entries=128,
        disk_guid=guid.bytes_le,
        pgpt_region_lba=2 + entries_sectors,
        sgpt_region_lba=entries_sectors + 1)
    path = tmp_path / "PGPT.img"
    path.write_bytes(pgpt)

    assert bk.disk_guid_from_pgpt(str(path)).upper() == guid_str.upper()


def test_disk_guid_from_pgpt_skips_allzero_guid(tmp_path):
    """MTK 设备磁盘 GUID 恒为 0，解析成空串（恢复时跳过校验）。"""
    from mtk_gpt import gpt
    from mtk_gpt.scatter import ResolvedPartition

    parts = [ResolvedPartition("boot_a", 0x100, 0x200, 0)]
    pgpt, _ = gpt.generate_gpt_images(parts, 200000 * 512, 512,
                                      disk_guid=b"\x00" * 16)
    path = tmp_path / "PGPT.img"
    path.write_bytes(pgpt)

    assert bk.disk_guid_from_pgpt(str(path)) == ""


# ---------------- 分区起始扇区一致性 ----------------

def _manifest_offsets(items):
    return bk.Manifest(items=[bk.BackupItem(name=n, file=n + ".bin",
                                            start_lba=s, size_bytes=0)
                              for n, s in items])


def test_partition_offsets_match_is_silent():
    m = _manifest_offsets([("boot_a", 2048), ("system", 4096)])
    meta = {"boot_a": {"offset": 2048 * 512}, "system": {"offset": 4096 * 512}}
    assert bk.match_partition_offsets(m, meta, 512) == []


def test_partition_offsets_mismatch_is_reported():
    m = _manifest_offsets([("boot_a", 2048)])
    meta = {"boot_a": {"offset": 8192 * 512}}
    bad = bk.match_partition_offsets(m, meta, 512)
    assert len(bad) == 1 and "2048" in bad[0] and "8192" in bad[0]


def test_partition_offsets_skips_absent_and_preloader_raw():
    m = _manifest_offsets([("boot_a", 2048)])
    # 设备表里没有这个分区（GPT 已重建）：无从比较，不算不一致
    assert bk.match_partition_offsets(m, {}, 512) == []
    # preloader 引导区项不是 GPT 分区，没有起始扇区可比
    m2 = bk.Manifest(items=[bk.BackupItem(name="preloader_raw_boot1",
                                          file="p.bin", start_lba=0)])
    assert bk.match_partition_offsets(m2, {"preloader_raw_boot1": {"offset": 0}}, 512) == []


def test_partition_offsets_without_sector_size_is_silent():
    m = _manifest_offsets([("boot_a", 2048)])
    assert bk.match_partition_offsets(m, {"boot_a": {"offset": 0}}, 0) == []


# ---------------- 哈希的进度与取消 ----------------
# GB 级备份的 SHA256 是几十秒到几分钟的重活：界面要能看到进展，也要能中途停。
# 取消用独立的 Cancelled 异常，调用方据此区分"用户取消"和"校验失败"。

def test_sha256_file_reports_progress_per_chunk(tmp_path):
    import hashlib
    data = b"a" * (3 * 1024 * 1024)          # 3 个 1MiB 块
    f = tmp_path / "x.bin"
    f.write_bytes(data)
    seen = []

    digest = bk.sha256_file(str(f), progress_cb=seen.append)

    assert seen == [1024 * 1024, 2 * 1024 * 1024, 3 * 1024 * 1024]
    assert digest == hashlib.sha256(data).hexdigest()


def test_sha256_file_cancel_raises_cancelled(tmp_path):
    f = tmp_path / "x.bin"
    f.write_bytes(b"a" * 0x1000)
    with pytest.raises(bk.Cancelled):
        bk.sha256_file(str(f), cancel=lambda: True)


def test_verify_backup_cancel_raises_cancelled(tmp_path):
    manifest, directory = _make_backup(tmp_path, sha256=None)
    with pytest.raises(bk.Cancelled):
        bk.verify_backup(manifest, directory, cancel=lambda: True)


def test_verify_backup_reports_total_progress(tmp_path):
    manifest, directory = _make_backup(tmp_path, sha256=None)   # boot_a.bin = b"hello"
    seen = []

    assert bk.verify_backup(manifest, directory,
                            progress_cb=lambda d, t: seen.append((d, t))) == []

    assert seen[0] == (0, 5)
    assert seen[-1] == (5, 5)


def test_make_manifest_reports_total_progress(tmp_path):
    (tmp_path / "boot_a.bin").write_bytes(b"x" * 16)
    parts = [{"name": "boot_a", "start_lba": 0, "size_bytes": 16}]
    seen = []

    m = bk.make_manifest({}, parts, str(tmp_path),
                         progress_cb=lambda d, t: seen.append((d, t)))

    assert m.items
    assert seen[-1] == (16, 16)
