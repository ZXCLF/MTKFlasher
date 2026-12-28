# -*- coding: utf-8 -*-
"""关键分区备份 / 恢复：分类、GPT 元数据、manifest 读写与校验。

纯逻辑模块，不直接碰设备：设备读写由界面层通过 mtkclient 的 r / w / wo 完成。
manifest.json 与 gpt.json 是落盘契约，字段名与 FORMAT / VERSION 不能改。
"""
import hashlib
import json
import os
import re
import struct
import time
from zlib import crc32

FORMAT = "MTKFLASH_DEEP_BACKUP"
VERSION = 1
GPT_FORMAT = "MTKFLASH_GPT_BACKUP"

# 关键分区（变砖/丢 IMEI/丢校准的高危区），默认勾选。
CRITICAL = (
    "nvram", "nvdata", "persist", "proinfo", "seccfg", "frp", "misc",
    "protect1", "protect2", "nvcfg",
    # OPPO / OnePlus 专属：固件包里没有，丢了无法再生成。
    "oplus_custom", "splash_odm",
    "oplusreserve1", "oplusreserve2", "oplusreserve3",
    "oplusreserve5", "oplusreserve6",   # 无 oplusreserve4
    "ocdt", "otp", "flashinfo", "vb", "para",
    # 一机一码 / 基带净缺口：体积很小，纳入默认备份零成本。
    "sec1",
    "md_sec",
    "connsys_bt", "connsys_wifi",
)
BOOT = (
    "boot", "init_boot", "vendor_boot", "dtbo", "vbmeta",
    "vbmeta_system", "vbmeta_vendor", "lk", "bootloader", "tee", "gz",
    "preloader", "preloader_a", "preloader_b",
)
SYSTEM = ("super", "system", "vendor", "product", "odm", "system_ext",
          "vendor_dlkm", "system_dlkm")
MODEM = ("modem", "md1img", "md1dsp", "dsp", "spmfw", "scp",
         "sspm", "mcupm", "ccu", "vcp", "gpueb", "apusys", "connsys")
USERDATA = ("userdata", "metadata", "cache")
# 恢复出厂会清、含用户数据的分区。persist 不在此列：它存基带/RF 校准数据，
# 清了可能无信号，归 CRITICAL 侧保护。
FACTORY_RESET = ("userdata", "cache", "metadata")

GROUP_ORDER = ("gpt", "critical", "boot", "system", "modem", "userdata", "other")

# 语义分类（与 group 是两套口径）：一个分区可同时属于多个分类。
# 成员写的是不含 _a/_b 槽后缀的基名。
BASEBAND = (
    "nvram", "nvdata", "nvcfg", "md_sec",
    "connsys_bt", "connsys_wifi", "connsys_gnss",
)
BOOTCHAIN = (
    "preloader", "lk", "bootloader", "boot", "init_boot", "vendor_boot",
    "dtbo", "tee", "gz", "vbmeta", "vbmeta_system", "vbmeta_vendor",
    # 引导相关的小结构分区：misc/para = A/B 槽标志、vb = verified boot、
    # flashinfo = flash 参数。
    "misc", "para", "vb", "flashinfo",
)
ONECODE = (
    "oplus_custom", "splash_odm",
    "oplusreserve1", "oplusreserve2", "oplusreserve3",
    "oplusreserve5", "oplusreserve6",
    "ocdt", "seccfg", "sec1", "proinfo", "frp", "otp",
    "persist", "protect1", "protect2",
    "nvram", "nvdata",
)
CATEGORIES = {
    "baseband": BASEBAND,
    "bootchain": BOOTCHAIN,
    "onecode": ONECODE,
}
CATEGORY_LABEL = {
    "baseband": "基带",
    "bootchain": "引导链",
    "onecode": "一机一码",
}

# 写/擦危险分区：决定弹哪种确认框，不参与备份分组。
_R_BOOT = "引导链分区：写错或写入不完整会导致设备无法启动"
_R_RF = "基带/射频校准：覆盖后可能丢 IMEI、无信号或 MAC 变化，固件包无法恢复"
_R_ID = "一机一码/安全数据：出厂逐台写入，覆盖后不可再生，可能锁死设备"
_R_SLOT = "引导控制结构：存 A/B 槽位标志与校验状态，写错会启动到错误槽位"

DANGER_WRITE = {
    "preloader": "第一级引导，刷错或写不完整会无法进入 preloader（硬砖）",
    "lk": _R_BOOT, "bootloader": _R_BOOT, "boot": _R_BOOT,
    "init_boot": _R_BOOT, "vendor_boot": _R_BOOT, "recovery": _R_BOOT,
    "dtbo": _R_BOOT, "tee": _R_BOOT, "tee1": _R_BOOT, "tee2": _R_BOOT,
    "gz": _R_BOOT, "md1img": _R_BOOT, "spmfw": _R_BOOT, "scp": _R_BOOT,
    "ssp": _R_BOOT, "mcupm": _R_BOOT,
    "vbmeta": "校验启动元数据：写错会触发 verified boot 失败，无法开机",
    "vbmeta_system": "校验启动元数据：写错会触发 verified boot 失败，无法开机",
    "vbmeta_vendor": "校验启动元数据：写错会触发 verified boot 失败，无法开机",
    "nvram": _R_RF, "nvdata": _R_RF, "md_sec": _R_RF,
    "connsys_bt": _R_RF, "connsys_wifi": _R_RF,
    "seccfg": "引导锁状态与防回滚计数，写错可能永久锁死引导",
    "frp": _R_ID, "proinfo": _R_ID, "persist": _R_ID, "otp": _R_ID,
    "sec1": _R_ID, "protect1": _R_ID, "protect2": _R_ID, "ocdt": _R_ID,
    "oplus_custom": _R_ID, "splash_odm": _R_ID,
    "oplusreserve1": _R_ID, "oplusreserve2": _R_ID, "oplusreserve3": _R_ID,
    "oplusreserve5": _R_ID, "oplusreserve6": _R_ID, "nvcfg": _R_ID,
    "misc": _R_SLOT, "para": _R_SLOT, "vb": _R_SLOT, "flashinfo": _R_SLOT,
}

# 刷固件包时，引导链分区是"本来就该写"的，不算不可逆丢数据。
FIRMWARE_BOOT_CHAIN = frozenset({
    "preloader", "lk", "bootloader", "boot", "init_boot", "vendor_boot",
    "recovery", "dtbo", "tee", "tee1", "tee2", "gz", "md1img", "spmfw",
    "scp", "ssp", "mcupm", "vbmeta", "vbmeta_system", "vbmeta_vendor",
})

# 槽位 → preloader 引导区（A 槽 = boot1，B 槽 = boot2）。
SLOT2BOOT = {"_a": "boot1", "_b": "boot2"}

# preloader 引导区备份项的名字前缀：标记这是 boot 区裸镜像，不是 GPT 分区。
PRELOADER_RAW_PREFIX = "preloader_raw_"

# 真机（MT6991 UFS）实测 boot 区 4MB；请求更大时 mtkclient 会按区容量 clamp。
PRELOADER_REGION_SIZE = 0x400000


class BackupError(Exception):
    pass


class Cancelled(Exception):
    """耗时操作被用户取消（GB 级哈希等）。

    与 BackupError 分开：取消不是"备份/校验失败"，调用方据此区分提示文案。
    """


# ---------------- 分区分类 ----------------
def _slot_base(name):
    """去掉 A/B 槽后缀（_a / _b）。"""
    return re.sub(r"_[ab]$", "", name or "", flags=re.I)


def group_of(name):
    base = _slot_base(name).lower()
    for group, members in (("critical", CRITICAL), ("boot", BOOT),
                           ("system", SYSTEM), ("modem", MODEM),
                           ("userdata", USERDATA)):
        if base in members:
            return group
    return "other"


def is_factory_reset(name):
    return _slot_base(name).lower() in FACTORY_RESET


def in_category(name, category):
    members = CATEGORIES.get(category)
    if not members:
        return False
    return _slot_base(name).lower() in members


def category_names(name):
    base = _slot_base(name).lower()
    return {key for key, members in CATEGORIES.items() if base in members}


def is_recommended(name):
    """「选基带+引导链+一机一码」按钮的推荐集。"""
    return bool(category_names(name))


def danger_reason(name):
    """单独写/擦该分区的危险原因；空串 = 可当普通分区处理。"""
    return DANGER_WRITE.get(_slot_base(name).lower(), "")


def firmware_danger_reason(name):
    """刷固件包时该分区是否"绝不该被固件包版本覆盖"（空串 = 可默认勾选）。"""
    if _slot_base(name).lower() in FIRMWARE_BOOT_CHAIN:
        return ""
    return danger_reason(name)


def safe_stem(name):
    """分区名 → 可安全用作文件名的片段（不含扩展名）。"""
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", name or "")
    if stem in ("", ".", ".."):
        return "partition"
    return stem


def safe_filename(name):
    return safe_stem(name) + ".bin"


def sha256_file(path, progress_cb=None, cancel=None):
    """算文件 SHA256；progress_cb(done_bytes)，cancel() 为真时抛 Cancelled。"""
    digest = hashlib.sha256()
    done = 0
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            if cancel is not None and cancel():
                raise Cancelled("已取消")
            digest.update(block)
            done += len(block)
            if progress_cb is not None:
                progress_cb(done)
    return digest.hexdigest()


def guid_comparable(g):
    """该磁盘 GUID 能否用于比对（空串与全 0 都不能）。"""
    if not g:
        return False
    compact = g.replace("-", "").replace(" ", "")
    return bool(compact) and set(compact) != {"0"}


# ---------------- GPT 元数据 ----------------
def _gpt_header_offset(data, minimum):
    """在偏移 512 / 4096 处找 "EFI PART" 签名；找不到返回 None。"""
    for sector in (512, 4096):
        if len(data) >= sector + minimum and data[sector:sector + 8] == b"EFI PART":
            return sector
    return None


def disk_guid_from_pgpt(pgpt_path):
    """从 pgpt.bin 解析磁盘 GUID；失败或全 0 返回空串。"""
    try:
        with open(pgpt_path, "rb") as handle:
            data = handle.read()
        offset = _gpt_header_offset(data, 72)
        if offset is None:
            return ""
        raw = data[offset + 56:offset + 72]
        if len(raw) != 16:
            return ""
        # GUID 混合端序：前 3 字段小端，后 2 字段大端。
        part1, part2, part3 = struct.unpack("<IHH", raw[:8])
        guid = "%08x-%04x-%04x-%s-%s" % (
            part1, part2, part3, raw[8:10].hex(), raw[10:16].hex())
        return guid if guid_comparable(guid) else ""
    except Exception:
        return ""


def active_slot_from_misc(misc_path):
    """从 misc（或 para）镜像解析当前激活槽：偏移 0x800 读 2 字节。"""
    try:
        with open(misc_path, "rb") as handle:
            handle.seek(0x800)
            raw = handle.read(2)
        if len(raw) != 2:
            return ""
        text = raw.decode("utf-8", "replace").rstrip("\x00")
        if text in ("_a", "a"):
            return "_a"
        if text in ("_b", "b"):
            return "_b"
    except Exception:
        pass
    return ""


def resolve_preloader_boot(active_slot, manual):
    """决定 preloader 写到哪个 boot 区。

    返回 (boot, source)：manual 优先；否则按激活槽映射。
    boot 为空串 = 既没检测也没手动选择。
    """
    if manual in ("boot1", "boot2"):
        return manual, "manual"
    boot = SLOT2BOOT.get(active_slot or "", "")
    return boot, ("slot" if boot else "")


def preloader_region_size(meta, boot):
    """返回 DA 探测到的 boot1/boot2 实际容量；未知返回 0。"""
    key = {"boot1": "boot1_size", "boot2": "boot2_size"}.get(str(boot or ""))
    if not key:
        return 0
    try:
        return max(0, int((meta or {}).get(key) or 0))
    except Exception:
        return 0


def is_preloader_raw(name):
    return str(name or "").startswith(PRELOADER_RAW_PREFIX)


def preloader_raw_boot(name):
    if not is_preloader_raw(name):
        return ""
    return name[len(PRELOADER_RAW_PREFIX):]


def gpt_has_entries(pgpt_path):
    """主 GPT 镜像是否有效且含分区条目。"""
    try:
        with open(pgpt_path, "rb") as handle:
            data = handle.read()
        offset = _gpt_header_offset(data, 92)
        if offset is None:
            return False
        count = struct.unpack_from("<I", data, offset + 80)[0]
        return count > 0
    except Exception:
        return False


def backup_lba_from_pgpt(pgpt_path):
    """从主 GPT 镜像解析 BackupLBA；失败返回 0。"""
    try:
        with open(pgpt_path, "rb") as handle:
            data = handle.read()
        offset = _gpt_header_offset(data, 72)
        if offset is None:
            return 0
        raw = data[offset + 0x20:offset + 0x28]
        if len(raw) != 8:
            return 0
        return struct.unpack("<Q", raw)[0]
    except Exception:
        return 0


def sgpt_offset(total_sectors, size, sector_size):
    """备份 GPT 在盘尾的写入偏移（字节）；无法定位时返回 0。"""
    try:
        total = int(total_sectors or 0)
        sector = int(sector_size or 0)
        size = int(size or 0)
    except (TypeError, ValueError):
        return 0
    if total <= 0 or sector <= 0 or size <= 0:
        return 0
    sectors = (size + sector - 1) // sector
    offset = (total - sectors) * sector
    return offset if offset > 0 else 0


def rebuild_sgpt_from_pgpt(pgpt_data, total_sectors):
    """由主 GPT 原始数据在本地重建备份 GPT（纯函数，返回 bytes）。"""
    try:
        sector = 0
        for candidate in (512, 4096):
            if len(pgpt_data) >= candidate + 92 \
                    and pgpt_data[candidate:candidate + 8] == b"EFI PART":
                sector = candidate
                break
        if not sector:
            raise BackupError("主 GPT 头未找到（EFI PART 签名）")
        header = pgpt_data[sector:sector + 92]
        if len(header) < 92:
            raise BackupError("主 GPT 头不完整")
        header_size = struct.unpack("<I", header[12:16])[0] or 92
        num_entries = struct.unpack("<I", header[80:84])[0]
        entry_size = struct.unpack("<I", header[84:88])[0]
        entry_lba = struct.unpack("<Q", header[72:80])[0]
        header_copy = bytearray(pgpt_data[sector:sector + header_size])
        entries = pgpt_data[entry_lba * sector:
                            entry_lba * sector + num_entries * entry_size]
        if len(entries) != num_entries * entry_size:
            raise BackupError("主 GPT 分区数组不完整")
        total = int(total_sectors or 0)
        if total <= 0:
            raise BackupError("缺少总扇区数，无法定位备份 GPT")
        if entry_size <= 0 or num_entries <= 0:
            raise BackupError("主 GPT 表项参数异常（num=%d, size=%d）"
                              % (num_entries, entry_size))
        entry_sectors = (num_entries * entry_size + sector - 1) // sector
        if total <= entry_sectors + 1:
            raise BackupError("总扇区数（%d）容不下备份 GPT（%d 个扇区）"
                              % (total, entry_sectors + 1))
        # 备份头：current 指向盘尾，backup 指向主头，entry 指向备份表项。
        struct.pack_into("<Q", header_copy, 24, total - 1)
        struct.pack_into("<Q", header_copy, 32, 1)
        struct.pack_into("<Q", header_copy, 72, total - entry_sectors - 1)
        header_copy[16:20] = b"\x00" * 4
        struct.pack_into("<I", header_copy, 16, crc32(bytes(header_copy)))
        out = bytearray((entry_sectors + 1) * sector)
        out[:len(entries)] = entries
        out[-sector:-sector + header_size] = header_copy
        return bytes(out)
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError("重建备份 GPT 失败：%s" % exc)


def save_gpt_backup(directory, pgpt_path, sgpt_path, meta):
    """把主/备 GPT 复制进备份目录并写 gpt.json（含双份 SHA256）。"""
    os.makedirs(directory, exist_ok=True)
    primary_path = os.path.join(directory, "primary.bin")
    backup_path = os.path.join(directory, "backup.bin")
    with open(pgpt_path, "rb") as handle:
        primary = handle.read()
    with open(sgpt_path, "rb") as handle:
        backup = handle.read()
    with open(primary_path, "wb") as handle:
        handle.write(primary)
    with open(backup_path, "wb") as handle:
        handle.write(backup)
    info = {
        "format": GPT_FORMAT,
        "version": 1,
        "sector_size": int(meta.get("sector_size") or 0),
        "total_sectors": int(meta.get("total_sectors") or 0),
        "disk_size": int(meta.get("disk_size") or 0),
        "disk_guid": disk_guid_from_pgpt(primary_path),
        "primary_sha256": hashlib.sha256(primary).hexdigest(),
        "backup_sha256": hashlib.sha256(backup).hexdigest(),
        "primary_length": len(primary),
        "backup_length": len(backup),
    }
    with open(os.path.join(directory, "gpt.json"), "w", encoding="utf-8") as handle:
        json.dump(info, handle, ensure_ascii=False, indent=2)
    return info


def load_gpt_backup(directory):
    """读取并校验 GPT 备份（gpt.json + primary.bin + backup.bin）。"""
    gpt_json = os.path.join(directory, "gpt.json")
    primary_path = os.path.join(directory, "primary.bin")
    backup_path = os.path.join(directory, "backup.bin")
    missing = [os.path.basename(path)
               for path in (gpt_json, primary_path, backup_path)
               if not os.path.isfile(path)]
    if missing:
        raise BackupError("GPT 备份缺少：" + "、".join(missing))
    try:
        with open(gpt_json, "r", encoding="utf-8") as handle:
            info = json.load(handle)
        if not isinstance(info, dict):
            raise ValueError("gpt.json 不是对象")
    except Exception as exc:
        raise BackupError("读取 gpt.json 失败：%s" % exc)
    try:
        version = int(info.get("version") or 0)
    except Exception:
        version = -1
    if info.get("format") != GPT_FORMAT or version != 1:
        raise BackupError("不支持的 GPT 备份格式")
    with open(primary_path, "rb") as handle:
        primary = handle.read()
    with open(backup_path, "rb") as handle:
        backup = handle.read()
    if hashlib.sha256(primary).hexdigest() != info.get("primary_sha256"):
        raise BackupError("pgpt.bin SHA256 校验失败")
    if hashlib.sha256(backup).hexdigest() != info.get("backup_sha256"):
        raise BackupError("sgpt.bin SHA256 校验失败")
    if len(primary) != info.get("primary_length") or \
            len(backup) != info.get("backup_length"):
        raise BackupError("GPT 备份长度与元数据不一致")
    return info


# ---------------- 清单 ----------------
_ITEM_FIELDS = ("name", "file", "size", "sha256", "start_lba",
                "size_bytes", "group")
_MANIFEST_FIELDS = ("created", "model", "platform", "sector_size",
                    "total_sectors", "disk_size", "disk_guid", "gpt", "notes")


class BackupItem(object):
    __slots__ = _ITEM_FIELDS

    def __init__(self, name, file, size=0, sha256="", start_lba=0,
                 size_bytes=0, group="other"):
        self.name = name
        self.file = file
        self.size = int(size or 0)
        self.sha256 = sha256
        self.start_lba = int(start_lba or 0)
        self.size_bytes = int(size_bytes or 0)
        self.group = group

    def as_dict(self):
        return {field: getattr(self, field) for field in _ITEM_FIELDS}


class Manifest(object):
    def __init__(self, created="", model="", platform="", sector_size=0,
                 total_sectors=0, disk_size=0, disk_guid="", items=None,
                 gpt=None, notes=None):
        self.created = created
        self.model = model
        self.platform = platform
        self.sector_size = int(sector_size or 0)
        self.total_sectors = int(total_sectors or 0)
        self.disk_size = int(disk_size or 0)
        self.disk_guid = disk_guid
        self.items = list(items or [])
        self.gpt = dict(gpt or {})
        self.notes = list(notes or [])

    def as_dict(self):
        data = {"format": FORMAT, "version": VERSION}
        for field in _MANIFEST_FIELDS:
            data[field] = getattr(self, field)
        data["items"] = [item.as_dict() for item in self.items]
        return data


def make_manifest(meta, partitions, directory, selected=None, gpt=None,
                  notes=None, progress_cb=None, cancel=None):
    """由已落盘的分区镜像生成清单并校验文件。"""
    wanted = set(selected) if selected is not None else None
    entries = []
    for partition in partitions:
        name = str(partition.get("name") or "")
        if not name:
            continue
        if wanted is not None and name not in wanted:
            continue
        filename = safe_filename(name)
        path = os.path.join(directory, filename)
        if not os.path.isfile(path):
            raise BackupError("缺少备份文件：" + path)
        entries.append((partition, name, filename, path))
    if not entries:
        raise BackupError("没有可备份的分区")
    total = sum(os.path.getsize(path) for _p, _n, _f, path in entries)
    items = []
    done = 0
    for partition, name, filename, path in entries:
        size = os.path.getsize(path)

        def report(offset, _done=done):
            if progress_cb is not None:
                progress_cb(_done + offset, total)

        digest = sha256_file(path, progress_cb=report, cancel=cancel)
        items.append(BackupItem(
            name=name, file=filename, size=size, sha256=digest,
            start_lba=int(partition.get("start_lba") or 0),
            size_bytes=int(partition.get("size_bytes") or size),
            group=group_of(name),
        ))
        done += size
    if progress_cb is not None:
        progress_cb(total, total)
    return Manifest(
        created=time.strftime("%Y-%m-%d %H:%M:%S"),
        model=str(meta.get("model") or ""),
        platform=str(meta.get("platform") or ""),
        sector_size=int(meta.get("sector_size") or 0),
        total_sectors=int(meta.get("total_sectors") or 0),
        disk_size=int(meta.get("disk_size") or 0),
        disk_guid=str(meta.get("disk_guid") or ""),
        items=items, gpt=dict(gpt or {}), notes=list(notes or []),
    )


def save_manifest(manifest, directory):
    path = os.path.join(directory, "manifest.json")
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(manifest.as_dict(), handle, ensure_ascii=False, indent=2)
    os.replace(temp, path)
    return path


def load_manifest(directory):
    path = os.path.join(directory, "manifest.json")
    if not os.path.isfile(path):
        raise BackupError("备份目录缺少 manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("manifest.json 不是对象")
    except Exception as exc:
        raise BackupError("读取 manifest.json 失败：%s" % exc)
    try:
        version = int(data.get("version") or 0)
    except Exception:
        version = -1
    if data.get("format") != FORMAT or version != VERSION:
        raise BackupError("不支持的备份格式")
    items = []
    for entry in data.get("items") or []:
        name = str(entry.get("name") or "")
        filename = str(entry.get("file") or "")
        if not name or not filename or os.path.basename(filename) != filename:
            raise BackupError("备份清单包含非法文件名")
        items.append(BackupItem(
            name=name, file=filename, size=int(entry.get("size") or 0),
            sha256=str(entry.get("sha256") or ""),
            start_lba=int(entry.get("start_lba") or 0),
            size_bytes=int(entry.get("size_bytes") or 0),
            group=str(entry.get("group") or group_of(name)),
        ))
    return Manifest(
        created=str(data.get("created") or ""),
        model=str(data.get("model") or ""),
        platform=str(data.get("platform") or ""),
        sector_size=int(data.get("sector_size") or 0),
        total_sectors=int(data.get("total_sectors") or 0),
        disk_size=int(data.get("disk_size") or 0),
        disk_guid=str(data.get("disk_guid") or ""),
        items=items, gpt=dict(data.get("gpt") or {}),
        notes=list(data.get("notes") or []),
    )


# ---------------- 恢复前校验 ----------------
def verify_backup(manifest, directory, progress_cb=None, cancel=None):
    """校验备份文件本身：存在 + 大小 + SHA256。返回错误列表。"""
    errors = []
    sizes = {}
    total = 0
    for item in manifest.items:
        path = os.path.join(directory, item.file)
        if os.path.isfile(path):
            size = os.path.getsize(path)
            sizes[item.file] = size
            total += size
    done = 0
    for item in manifest.items:
        path = os.path.join(directory, item.file)
        if not os.path.isfile(path):
            errors.append("缺少文件：" + item.name)
            continue
        actual = sizes.get(item.file, 0)
        # 0 字节一律拒绝：引擎读失败时 writedata 已建出空文件，manifest 记的
        # 正是"0 字节 + 空文件 SHA256"，自洽到 SHA256 校验不出来。
        if actual == 0:
            errors.append("备份文件为空（读取可能失败）：" + item.name)
            continue
        if progress_cb is not None:
            progress_cb(done, total)

        def report(offset, _done=done):
            if progress_cb is not None:
                progress_cb(_done + offset, total)

        if not item.sha256:
            errors.append("清单缺少 SHA256：" + item.name)
        elif sha256_file(path, progress_cb=report, cancel=cancel) != item.sha256:
            errors.append("SHA256 不一致：" + item.name)
        if item.size and actual != item.size:
            errors.append("大小不一致：" + item.name)
        done += actual
    if progress_cb is not None:
        progress_cb(total, total)
    return errors


def match_target(manifest, target):
    """校验备份与目标设备是否匹配：扇区 / 容量 / GUID / 机型 / 平台。"""
    errors = []
    target_sector = target.get("sector_size")
    if manifest.sector_size and target_sector and \
            manifest.sector_size != int(target_sector):
        errors.append("扇区大小不一致（备份 %d / 设备 %d）"
                      % (manifest.sector_size, int(target_sector)))
    target_total = target.get("total_sectors")
    if manifest.total_sectors and target_total and \
            manifest.total_sectors != int(target_total):
        errors.append("磁盘容量不一致（备份 %d 扇区 / 设备 %d 扇区）"
                      % (manifest.total_sectors, int(target_total)))
    target_guid = target.get("disk_guid", "")
    if guid_comparable(manifest.disk_guid) and guid_comparable(target_guid) \
            and manifest.disk_guid.upper() != str(target_guid).upper():
        errors.append("磁盘 GUID 不一致（换卡/非原机，恢复会破坏数据）")
    if manifest.model and target.get("model") and \
            manifest.model.upper() != str(target["model"]).upper():
        errors.append("机型不一致")
    if manifest.platform and target.get("platform") and \
            manifest.platform.upper() != str(target["platform"]).upper():
        errors.append("平台/芯片不一致")
    return errors


def match_partition_offsets(manifest, partition_meta, sector_size):
    """比对清单记录的起始扇区与设备当前分区表，返回不一致项描述列表。"""
    bad = []
    try:
        sector = int(sector_size or 0)
    except (TypeError, ValueError):
        return bad
    if not sector:
        return bad
    for item in manifest.items:
        if is_preloader_raw(item.name) or not item.start_lba:
            continue
        meta = (partition_meta or {}).get(item.name)
        if not meta:
            continue
        current = int(meta.get("offset") or 0) // sector
        if current != item.start_lba:
            bad.append("「%s」备份起于扇区 %d，设备上是 %d"
                       % (item.name, item.start_lba, current))
    return bad
