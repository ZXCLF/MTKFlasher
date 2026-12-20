# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
GPT structures, serialization, CRC handling, generation, patching, and
inspection logic.

This module is agnostic about how partition metadata is sourced — it
operates on resolved LBA ranges rather than scatter-file concepts.
"""

import struct
import uuid
import zlib
from pathlib import Path

from mtk_gpt.scatter import ResolvedPartition

GPT_SIGNATURE = b"EFI PART"
GPT_REVISION = 0x00010000
GPT_HEADER_SIZE = 92
ENTRY_SIZE = 128
NUM_ENTRIES_DEFAULT = 128

MTK_TYPE_GUID = bytes.fromhex("a2a0d0ebe5b9334487c068b6b72699c7")
MTK_GUID_SUFFIX = bytes.fromhex("c23988449bb000cb43c9ccd4")


def mtk_unique_guid(index: int) -> bytes:
    return struct.pack("<I", index) + MTK_GUID_SUFFIX



def build_entry_bytes(name: str, first_lba: int, last_lba: int, guid_index: int) -> bytes:
    type_guid = MTK_TYPE_GUID
    unique_guid = mtk_unique_guid(guid_index)
    attrs = 0
    name_utf16 = name.encode("utf-16-le")
    name_field = name_utf16[:72].ljust(72, b"\x00")
    return (type_guid + unique_guid +
            struct.pack("<QQQ", first_lba, last_lba, attrs) +
            name_field)


def build_entries_table(resolved: list[ResolvedPartition], num_entries: int) -> bytes:
    entries = bytearray(num_entries * ENTRY_SIZE)
    if len(resolved) > num_entries:
        raise ValueError(f"{len(resolved)} partitions but only {num_entries} entry slots")
    for i, r in enumerate(resolved):
        entries[i * ENTRY_SIZE:(i + 1) * ENTRY_SIZE] = build_entry_bytes(
            r.name, r.first_lba, r.last_lba, r.guid_index)
    return bytes(entries)


def build_protective_mbr(total_lba: int, sector_size: int) -> bytes:
    mbr = bytearray(sector_size)
    part_lba_count = min(total_lba - 1, 0xFFFFFFFF)
    entry = struct.pack("<B3sB3sII", 0x00, b"\x00\x00\x00", 0xEE,
                         b"\x00\x00\x00", 1, part_lba_count)
    mbr[0x1BE:0x1BE + len(entry)] = entry
    mbr[0x1FE:0x1FE + 2] = b"\x55\xaa"
    return bytes(mbr)


def build_gpt_header(*, my_lba: int, alt_lba: int, first_usable: int, last_usable: int,
                      disk_guid: bytes, entries_lba: int, num_entries: int,
                      entries_crc: int, sector_size: int) -> bytes:
    hdr = bytearray(sector_size)
    hdr[0:8] = GPT_SIGNATURE
    struct.pack_into("<I", hdr, 8, GPT_REVISION)
    struct.pack_into("<I", hdr, 12, GPT_HEADER_SIZE)
    struct.pack_into("<I", hdr, 20, 0)
    struct.pack_into("<Q", hdr, 24, my_lba)
    struct.pack_into("<Q", hdr, 32, alt_lba)
    struct.pack_into("<Q", hdr, 40, first_usable)
    struct.pack_into("<Q", hdr, 48, last_usable)
    hdr[56:72] = disk_guid
    struct.pack_into("<Q", hdr, 72, entries_lba)
    struct.pack_into("<I", hdr, 80, num_entries)
    struct.pack_into("<I", hdr, 84, ENTRY_SIZE)
    struct.pack_into("<I", hdr, 88, entries_crc)

    header_crc = zlib.crc32(bytes(hdr[0:GPT_HEADER_SIZE])) & 0xFFFFFFFF
    struct.pack_into("<I", hdr, 16, header_crc)
    return bytes(hdr)


def make_disk_guid(existing: bytes | None) -> bytes:
    if existing:
        return existing
    return uuid.uuid4().bytes_le


def _iter_entries(entries_bytes: bytes, num_entries: int):
    """Yield (name, first_lba, last_lba) for every non-empty entry slot."""
    for i in range(num_entries):
        off = i * ENTRY_SIZE
        e = entries_bytes[off:off + ENTRY_SIZE]
        if len(e) < ENTRY_SIZE or e[0:16] == b"\x00" * 16:
            continue
        first_lba, last_lba = struct.unpack_from("<QQ", e, 32)
        name = e[56:56 + 72].decode("utf-16-le").rstrip("\x00")
        yield name, first_lba, last_lba


def _validate_geometry(entries_bytes: bytes, num_entries: int, entries_sectors: int,
                       sector_size: int, total_lba: int, first_usable: int, last_usable: int,
                       pgpt_image_bytes: int, sgpt_image_bytes: int,
                       pgpt_region_lba: int | None, sgpt_region_lba: int | None) -> None:
    """Reject layouts that are CRC-valid but unusable on a device.

    CRC 自洽只说明镜像结构完整，不说明它描述了一张合理的表。表项压进保留区、
    分区越出 last_usable、备份表项的 entries_lba 指不到它真正落盘的位置，都会
    让设备读到一张错表，而镜像本身看起来完全正常——这是最难排查的一类故障。
    """
    if last_usable < first_usable:
        raise ValueError(
            "磁盘容量不足以容纳 GPT 自身（first_usable=%d > last_usable=%d）："
            "请确认「磁盘容量」填的是整机实际容量，或减少分区表项数。"
            % (first_usable, last_usable))
    if first_usable < 2 + entries_sectors:
        raise ValueError(
            "pgpt 保留区（%d 扇区）容不下 %d 个表项（%d 扇区）："
            "表项会压进第一个可用扇区。请把 scatter 里 pgpt 的大小改大，"
            "或减少 num_entries。"
            % (first_usable, num_entries, entries_sectors))
    for name, first, last in _iter_entries(entries_bytes, num_entries):
        # --exclude 的实现是"把分区挪到盘尾之外"（见 cli._apply_exclusions），
        # 让分区在表里存在但不可寻址，以此停用。这是刻意行为，不按越界处理。
        if first >= total_lba:
            continue
        if last < first:
            raise ValueError("分区 %s 长度为零或负（first=%d, last=%d）"
                             % (name, first, last))
        if first < first_usable or last > last_usable:
            raise ValueError(
                "分区 %s（LBA %d..%d）落在可用区间 %d..%d 之外："
                "写入后设备会读到越界表项，可能覆盖 GPT 保留区或相邻分区。"
                % (name, first, last, first_usable, last_usable))
    if pgpt_region_lba is not None and pgpt_image_bytes > pgpt_region_lba * sector_size:
        raise ValueError(
            "PGPT 镜像（%d 字节）超过 scatter 的 pgpt 区（%d 字节）："
            "刷写会覆盖第一个分区。请把 scatter 的 pgpt 区改大，或减少 num_entries。"
            % (pgpt_image_bytes, pgpt_region_lba * sector_size))
    if sgpt_region_lba is not None and sgpt_image_bytes != sgpt_region_lba * sector_size:
        raise ValueError(
            "SGPT 镜像（%d 字节）与 scatter 的 sgpt 区（%d 字节）不一致："
            "备份头里的 entries_lba 会指不到表项真正落盘的位置，备份 GPT 变成坏表。"
            % (sgpt_image_bytes, sgpt_region_lba * sector_size))


def assemble_images(entries_bytes: bytes, disk_size_bytes: int, sector_size: int,
                     num_entries: int = NUM_ENTRIES_DEFAULT,
                     disk_guid: bytes | None = None, image_block_bytes: int | None = None,
                     pgpt_region_lba: int | None = None, sgpt_region_lba: int | None = None,
                     first_usable_override: int | None = None):
    """Build (pgpt_bytes, sgpt_bytes) from an already-constructed entries table.

    image_block_bytes — 两个镜像的尺寸。None（默认）表示按各自的保留区推导：
    主表镜像 = pgpt 区，备份镜像 = sgpt 区。备份头必须正好落在保留区最后一个
    扇区，否则头里的 entries_lba 指不到表项真正落盘的位置（表项在镜像偏移 0）。
    旧实现固定 0x8000，在保留区不是 0x8000 时产出"CRC 合法但表项错位"的 SGPT。
    显式传入时保持原样，由 _validate_geometry 检查与保留区是否一致。
    """
    total_lba = disk_size_bytes // sector_size
    entries_sectors = -(-(num_entries * ENTRY_SIZE) // sector_size)

    my_lba = 1
    entries_lba_primary = 2
    alt_lba = total_lba - 1
    front_reserved = pgpt_region_lba if pgpt_region_lba is not None else (2 + entries_sectors)
    back_reserved = sgpt_region_lba if sgpt_region_lba is not None else (entries_sectors + 1)
    first_usable = first_usable_override if first_usable_override is not None else front_reserved
    last_usable = alt_lba - back_reserved + 1 - 1

    if image_block_bytes is None:
        pgpt_image_bytes = front_reserved * sector_size
        sgpt_image_bytes = back_reserved * sector_size
    else:
        pgpt_image_bytes = sgpt_image_bytes = image_block_bytes

    _validate_geometry(entries_bytes, num_entries, entries_sectors, sector_size,
                       total_lba, first_usable, last_usable,
                       pgpt_image_bytes, sgpt_image_bytes,
                       pgpt_region_lba, sgpt_region_lba)

    entries_crc = zlib.crc32(entries_bytes) & 0xFFFFFFFF
    guid = make_disk_guid(disk_guid)

    primary_header = build_gpt_header(
        my_lba=my_lba, alt_lba=alt_lba, first_usable=first_usable, last_usable=last_usable,
        disk_guid=guid, entries_lba=entries_lba_primary, num_entries=num_entries,
        entries_crc=entries_crc, sector_size=sector_size)

    backup_entries_lba = total_lba - back_reserved
    backup_header = build_gpt_header(
        my_lba=alt_lba, alt_lba=my_lba, first_usable=first_usable, last_usable=last_usable,
        disk_guid=guid, entries_lba=backup_entries_lba, num_entries=num_entries,
        entries_crc=entries_crc, sector_size=sector_size)

    mbr = build_protective_mbr(total_lba, sector_size)

    pgpt = bytearray(mbr + primary_header + entries_bytes)
    if len(pgpt) > pgpt_image_bytes:
        raise ValueError("PGPT 镜像（%d 字节）超过可用镜像尺寸（%d 字节）"
                         % (len(pgpt), pgpt_image_bytes))
    pgpt.extend(b"\x00" * (pgpt_image_bytes - len(pgpt)))

    sgpt = bytearray(entries_bytes)
    header_slot = sgpt_image_bytes - sector_size
    if len(sgpt) > header_slot:
        # 备份 GPT 的表项必须紧贴在盘尾头之前。表项放不下时旧实现用
        # sgpt[:header_slot] 静默截断，产出「表项被砍掉一半、头里的 entries CRC
        # 指向被截断数据」的 SGPT——看起来成功，实际是坏镜像。宁可拒绝。
        raise ValueError(
            "entries table (%d bytes) does not fit before the backup header at "
            "offset %d; raise image_block_bytes" % (len(entries_bytes), header_slot))
    if len(sgpt) < header_slot:
        sgpt.extend(b"\x00" * (header_slot - len(sgpt)))
    # 表项在前、备份头紧贴保留区最后一个扇区：结果长度恒为 sgpt_image_bytes。
    sgpt = sgpt[:header_slot] + bytearray(backup_header)

    return bytes(pgpt), bytes(sgpt)


def generate_gpt_images(resolved: list[ResolvedPartition], disk_size_bytes: int,
                         sector_size: int, num_entries: int = NUM_ENTRIES_DEFAULT,
                         disk_guid: bytes | None = None, image_block_bytes: int | None = None,
                         pgpt_region_lba: int | None = None, sgpt_region_lba: int | None = None,
                         first_usable_override: int | None = None):
    """Build a fresh entries table (new GUIDs) and assemble PGPT/SGPT from it."""
    entries_bytes = build_entries_table(resolved, num_entries)
    return assemble_images(entries_bytes, disk_size_bytes, sector_size,
                            num_entries=num_entries, disk_guid=disk_guid,
                            image_block_bytes=image_block_bytes,
                            first_usable_override=first_usable_override,
                            pgpt_region_lba=pgpt_region_lba, sgpt_region_lba=sgpt_region_lba)



def read_existing_entries(pgpt_path: str, sector_size: int):
    """Returns (dict[name -> (unique_guid_bytes, first_lba, last_lba)], header_bytes)
    by reading a PGPT.img (mbr + header @ sector1 + entries @ sector2+)."""
    data = Path(pgpt_path).read_bytes()
    header_off = sector_size
    if len(data) < header_off + GPT_HEADER_SIZE:
        raise ValueError("PGPT image is too small for a GPT header")
    hdr = data[header_off:header_off + GPT_HEADER_SIZE]
    if hdr[0:8] != GPT_SIGNATURE:
        raise ValueError("No 'EFI PART' signature found at expected header offset; "
                          "try a different --sector-size")
    header_size = struct.unpack_from("<I", hdr, 12)[0]
    if header_size < GPT_HEADER_SIZE or header_size > sector_size:
        raise ValueError("Invalid GPT header size: %d" % header_size)
    if len(data) < header_off + header_size:
        raise ValueError("PGPT image is truncated inside the GPT header")
    stored_header_crc = struct.unpack_from("<I", hdr, 16)[0]
    check = bytearray(data[header_off:header_off + header_size])
    check[16:20] = b"\x00" * 4
    if zlib.crc32(check) & 0xFFFFFFFF != stored_header_crc:
        raise ValueError("GPT header CRC mismatch; PGPT.img is corrupted")

    entries_lba = struct.unpack_from("<Q", hdr, 72)[0]
    num_entries = struct.unpack_from("<I", hdr, 80)[0]
    entry_size = struct.unpack_from("<I", hdr, 84)[0]
    if entries_lba == 0:
        raise ValueError("Invalid GPT entries LBA: 0")
    if entry_size != ENTRY_SIZE:
        raise ValueError("Unsupported GPT entry size: %d" % entry_size)
    if num_entries <= 0 or num_entries > 1024:
        raise ValueError("Invalid GPT entry count: %d" % num_entries)
    entries_off = entries_lba * sector_size
    entries_len = num_entries * ENTRY_SIZE
    if entries_off + entries_len > len(data):
        raise ValueError("PGPT image is truncated inside the partition entries")
    stored_entries_crc = struct.unpack_from("<I", hdr, 88)[0]
    if zlib.crc32(data[entries_off:entries_off + entries_len]) & 0xFFFFFFFF \
            != stored_entries_crc:
        raise ValueError("GPT partition entries CRC mismatch; PGPT.img is corrupted")

    result = {}
    for i in range(num_entries):
        off = entries_off + i * ENTRY_SIZE
        e = data[off:off + ENTRY_SIZE]
        if len(e) < ENTRY_SIZE or e[0:16] == b"\x00" * 16:
            continue
        unique_guid = e[16:32]
        first_lba, last_lba = struct.unpack_from("<QQ", e, 32)
        name = e[56:56 + 72].decode("utf-16-le").rstrip("\x00")
        result[name] = (unique_guid, first_lba, last_lba)
    return result, hdr
