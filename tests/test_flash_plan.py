# -*- coding: utf-8 -*-
"""ui.flash_plan 的集成测试。

用一份真实的 ColorOS MT6991 深刷包做 fixture（含 scatter.xml + 66 个镜像 +
super.img）。包路径通过环境变量 MTKFLASHER_PKG 指定；未设置或路径不存在时
相关测试 skip（不伪造数据，保证断言贴合真实 scatter/镜像）。
flash_plan 不碰设备、不碰 Qt，可完全离线测试。
"""
import os
import shutil

import pytest

from ui import flash_plan as fp

PKG = os.environ.get("MTKFLASHER_PKG", "")
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

needs_pkg = pytest.mark.skipif(
    not os.path.isdir(PKG), reason="未设置 MTKFLASHER_PKG 或深刷包路径不存在")


def _min_package(tmp_path):
    """把最小 scatter 夹具复制成 IMAGES/ 固件包目录，供离线解析测试。"""
    images = tmp_path / "IMAGES"
    images.mkdir()
    shutil.copy(os.path.join(FIXTURES, "scatter_min.xml"),
                images / "scatter.xml")
    (images / "boot.img").write_bytes(b"x" * 0x2000)
    (images / "seccfg.img").write_bytes(b"x" * 0x1000)
    return str(tmp_path)


def test_build_plan_skips_non_download_partitions(tmp_path):
    """scatter 标 is_download=false 的分区不能被纳入刷写清单。

    seccfg 等是一机一码/安全分区，固件包不负责写；按名 w 会用固件包版本
    覆盖设备独有数据。build_plan 曾因缺 continue 把它们带进来并默认勾选。
    """
    items, _ = fp.build_plan(_min_package(tmp_path), storage="ufs")
    names = {it.name for it in items}
    assert "boot" in names
    assert "seccfg" not in names, "is_download=false 的分区必须跳过"


def _flash_package(tmp_path):
    """scatter_flash.xml 版的固件包：含 boot 硬件区 preloader 与 userdata。"""
    images = tmp_path / "IMAGES"
    images.mkdir()
    shutil.copy(os.path.join(FIXTURES, "scatter_flash.xml"),
                images / "scatter.xml")
    (images / "preloader.bin").write_bytes(b"x" * 0x1000)
    (images / "boot.img").write_bytes(b"x" * 0x2000)
    (images / "userdata.img").write_bytes(b"x" * 0x1000)
    return str(tmp_path)


def test_preflight_uses_expanded_raw_size(tmp_path):
    """尺寸校验必须针对展开后的 raw，而不是 sparse 原文件。

    sparse 原文件通常远小于 raw；只查原文件会让"展开后超出分区"漏网，
    引擎按分区 sectors 写时静默截断（writeflash 的 length=min(fsize,length)）。
    """
    img = tmp_path / "system.img"
    img.write_bytes(b"x" * 64)              # sparse 原文件很小
    raw = tmp_path / "raw.img"
    raw.write_bytes(b"x" * 0x2000)          # 展开后 8KB > 分区 4KB
    it = fp.FlashItem("system", str(img), 0x1000, True, None, "", set())
    it.selected = True

    errors, _ = fp.preflight([it], expanded={"system": str(raw)})
    assert any("大于分区容量" in e for e in errors), errors


def test_preflight_allows_expanded_raw_within_partition(tmp_path):
    img = tmp_path / "system.img"
    img.write_bytes(b"x" * 64)
    raw = tmp_path / "raw.img"
    raw.write_bytes(b"x" * 0x1000)          # 展开后正好等于分区容量
    it = fp.FlashItem("system", str(img), 0x1000, True, None, "", set())
    it.selected = True

    errors, _ = fp.preflight([it], expanded={"system": str(raw)})
    assert not any("大于分区容量" in e for e in errors), errors


# ---------------- preflight：boot 区容量硬校验（H2 回归）----------------
# boot 区（preloader）走 wo 0x0 / w --parttype boot1 裸写，引擎不 clamp 到引导区
# 实际容量，镜像超过引导区大小会溢出覆盖相邻存储 => 硬砖。故 preflight 必须把它
# 当硬错误（errors，拒绝刷写），而非 warnings。这两条不依赖真机包，可离线跑。

def _boot_item(tmp_path, size, name="preloader_a", parttype="boot1"):
    """构造一个已勾选的 boot 区 FlashItem，镜像为 size 字节的临时文件。"""
    img = tmp_path / ("%s.bin" % name)
    img.write_bytes(b"x" * size)
    it = fp.FlashItem(name, str(img), 0x500000, False, parttype, "", set())
    it.selected = True
    return it


def test_preflight_rejects_oversize_boot_image(tmp_path):
    # 镜像 4MB+1 字节 > 引导区容量（backup.PRELOADER_REGION_SIZE）→ 硬错误拒绝
    from ui import backup as bk
    it = _boot_item(tmp_path, bk.PRELOADER_REGION_SIZE + 1)
    errors, _warns = fp.preflight([it])
    assert any("超过引导区容量" in e for e in errors), errors


def test_preflight_allows_fitting_boot_image(tmp_path):
    # 1MB 镜像在 4MB 引导区内 → 不报 boot 容量错误
    it = _boot_item(tmp_path, 0x100000)
    errors, _warns = fp.preflight([it])
    assert not any("引导区" in e for e in errors), errors


def test_preflight_boot_check_applies_to_both_slots(tmp_path):
    # boot1 / boot2 两条槽都要校验（每个槽独立引导区，超限各自拒绝）
    from ui import backup as bk
    a = _boot_item(tmp_path, bk.PRELOADER_REGION_SIZE + 1, "preloader_a", "boot1")
    b = _boot_item(tmp_path, bk.PRELOADER_REGION_SIZE + 1, "preloader_b", "boot2")
    errors, _warns = fp.preflight([a, b])
    assert sum("超过引导区容量" in e for e in errors) == 2


@needs_pkg
def test_find_scatter_locates_xml():
    path = fp.find_scatter(PKG)
    assert path and os.path.isfile(path)
    assert path.endswith(".xml")


@needs_pkg
def test_build_plan_returns_items_and_warnings():
    items, warnings = fp.build_plan(PKG, storage="ufs")
    assert items, "应至少解析出可刷分区"
    assert isinstance(warnings, list)


@needs_pkg
def test_build_plan_items_have_images():
    items, _ = fp.build_plan(PKG, storage="ufs")
    # build_plan 只保留能定位到镜像的分区
    for it in items:
        assert it.image, f"{it.name} 缺镜像"


@needs_pkg
def test_dangerous_partitions_not_selected():
    items, _ = fp.build_plan(PKG, storage="ufs")
    by_name = {it.name: it for it in items}
    # userdata 刷写会清用户数据；oplusreserve2 是一机一码防回滚 —— 默认必须不勾
    for name in ("userdata", "oplusreserve2"):
        if name in by_name:
            assert by_name[name].selected is False, f"{name} 应默认不勾"
            assert by_name[name].danger


@needs_pkg
def test_sparse_images_not_selected():
    items, _ = fp.build_plan(PKG, storage="ufs")
    for it in items:
        if it.sparse:
            assert it.selected is False, f"sparse 镜像 {it.name} 应默认不勾"


@needs_pkg
def test_preloader_items_carry_parttype():
    items, _ = fp.build_plan(PKG, storage="ufs")
    pre = [it for it in items if it.name.startswith("preloader")]
    assert pre, "应有 preloader 引导项"
    for it in pre:
        assert it.parttype in ("boot1", "boot2"), f"{it.name} 应带 boot 区 parttype"
        assert it.selected is False, "preloader 默认不勾（刷错硬砖）"


@needs_pkg
def test_super_item_defaults_unselected():
    items, _ = fp.build_plan(PKG, storage="ufs")
    sup = [it for it in items if it.name == fp.SUPER_NAME]
    assert sup, "应有 super 容器项"
    assert sup[0].selected is False
    assert sup[0].group == "super"


@needs_pkg
def test_ab_slots_present():
    items, _ = fp.build_plan(PKG, storage="ufs")
    names = {it.name for it in items}
    # MT6991 是 A/B 槽设备
    assert any(n.endswith("_a") for n in names)


@needs_pkg
def test_preflight_rejects_missing_image():
    from ui.flash_plan import FlashItem
    missing = FlashItem("ghost", os.path.join(PKG, "IMAGES", "nope.img"),
                        0x1000, False, None, "", set())
    missing.selected = True
    errors, _ = fp.preflight([missing])
    assert any("镜像不存在" in e for e in errors)


def test_preflight_rejects_oversize_image(tmp_path):
    # 引擎按分区 sectors 写、超出部分被 min(fsize, length) 截断 -> 必须硬拒绝
    from ui.flash_plan import FlashItem
    img = tmp_path / "boot.img"
    img.write_bytes(b"x" * 0x2000)
    it = FlashItem("boot", str(img), 0x1000, False, None, "", set())
    it.selected = True
    errors, _ = fp.preflight([it])
    assert any("大于分区容量" in e for e in errors), errors


def test_preflight_allows_image_equal_to_partition(tmp_path):
    from ui.flash_plan import FlashItem
    img = tmp_path / "boot.img"
    img.write_bytes(b"x" * 0x1000)
    it = FlashItem("boot", str(img), 0x1000, False, None, "", set())
    it.selected = True
    errors, _ = fp.preflight([it])
    assert not any("大于分区容量" in e for e in errors), errors


@needs_pkg
def test_preflight_rejects_sparse_selected():
    from ui.flash_plan import FlashItem
    sparse = FlashItem("sparse_part", os.path.join(PKG, "IMAGES", "super.img"),
                       0x1000, True, None, "", set())
    sparse.selected = True
    errors, _ = fp.preflight([sparse])
    assert any("sparse" in e for e in errors)


def test_preflight_accepts_expanded_sparse(tmp_path):
    """展开成 raw 后，preflight 不应再报 sparse 未展开。"""
    from ui.flash_plan import FlashItem
    img = tmp_path / "system.img"
    img.write_bytes(b"x" * 512)
    it = FlashItem("system", str(img), 0x1000, True, None, "", set())
    it.selected = True

    errors, _ = fp.preflight([it], expanded={"system"})
    assert not any("sparse" in e for e in errors), errors


def test_preflight_uses_da_boot_size(tmp_path):
    """DA 上报的 boot 区容量应优先于默认 4MB。"""
    from ui.flash_plan import FlashItem
    img = tmp_path / "preloader.bin"
    img.write_bytes(b"x" * 0x180000)          # 1.5MB
    it = FlashItem("preloader_a", str(img), 0x500000, False, "boot1", "", set())
    it.selected = True

    errors, _ = fp.preflight([it], boot_sizes={"boot1_size": 0x100000})
    assert any("超过引导区容量" in e for e in errors), errors

    errors, _ = fp.preflight([it], boot_sizes={"boot1_size": 0x200000})
    assert not any("引导区" in e for e in errors), errors


def test_image_index_prefers_root_and_is_deterministic(tmp_path):
    images = tmp_path / "IMAGES"
    images.mkdir()
    (images / "boot.img").write_bytes(b"root")
    sub = images / "sub"
    sub.mkdir()
    (sub / "boot.img").write_bytes(b"sub")
    (sub / "vendor.img").write_bytes(b"vendor")

    index = fp._build_image_index(str(tmp_path))
    assert index["boot.img"] == str(images / "boot.img")
    assert index["vendor.img"] == str(sub / "vendor.img")


@needs_pkg
def test_preflight_unselected_items_ignored():
    from ui.flash_plan import FlashItem
    ghost = FlashItem("ghost", os.path.join(PKG, "IMAGES", "nope.img"),
                      0x1000, False, None, "", set())
    ghost.selected = False       # 未勾选 -> 不参与校验
    errors, _ = fp.preflight([ghost])
    assert errors == []


@needs_pkg
def test_backup_covers_slot_aware():
    # 备份记 boot_a，待刷分区是 boot（无后缀）-> 槽位感知匹配应判为已覆盖
    assert fp.backup_covers("boot", ["boot_a", "vbmeta_a"])
    assert fp.backup_covers("boot_a", ["boot_a"])
    assert not fp.backup_covers("system", ["boot_a"])


# ---------------- build_commands：命令参数必须是 str ----------------
# worker 用 shlex.join(args)、main 用 " ".join(args) 拼日志，两者都只接受 str。
# 早期 preloader 分支把 os.path.getsize() 的 int 塞进 args，命令在发出前就抛
# TypeError，界面停在"操作中"——这条测试锁死该不变量。

def test_build_commands_preloader_args_are_str(tmp_path):
    img = tmp_path / "preloader_a.bin"
    img.write_bytes(b"x" * 1024)
    it = fp.FlashItem("preloader_a", str(img), 0x500000, False, "boot1", "", set())
    it.selected = True

    steps = fp.build_commands([it])
    assert steps, "preloader 项应生成一条裸写命令"
    args, label = steps[0]
    assert label == "preloader_a"
    assert args[0] == "wo"
    assert all(isinstance(a, str) for a in args), args


def test_build_commands_named_args_are_str(tmp_path):
    img = tmp_path / "boot.img"
    img.write_bytes(b"x" * 512)
    it = fp.FlashItem("boot", str(img), 0x1000, False, None, "", set())
    it.selected = True

    args, _label = fp.build_commands([it])[0]
    assert args == ["w", "boot", str(img)]
    assert all(isinstance(a, str) for a in args), args


# ---------------- 以下两条用合成固件包，不依赖真机包 ----------------

def test_dangerous_partitions_not_selected(tmp_path):
    """userdata 进得了清单，但必须默认不勾：刷它等同恢复出厂。"""
    items, _ = fp.build_plan(_flash_package(tmp_path), storage="ufs")
    ud = next(i for i in items if i.name == "userdata")
    assert ud.danger, "userdata 必须带危险原因"
    assert ud.selected is False, "危险分区不能默认勾选"


def test_preloader_items_carry_parttype(tmp_path):
    """boot 硬件区的 preloader 必须带 --parttype，且默认不勾（刷错槽 = 硬砖）。"""
    items, _ = fp.build_plan(_flash_package(tmp_path), storage="ufs")
    pre = next(i for i in items if i.name == "preloader")
    assert pre.parttype == "boot1"
    assert pre.selected is False
    pre.selected = True                       # 用户显式勾选后才生成命令
    steps = fp.build_commands([pre])
    assert len(steps) == 1
    args, _label = steps[0]
    assert args[:2] == ["wo", "0x0"]          # 走裸写，不按名 w
    assert "--parttype" in args and "boot1" in args


# ---------------- 危险分区：与 backup.danger_reason() 同口径（H1 回归）----------------
# 固件包把一机一码分区标成 is_download=true 时（官方刷机工具确实会写它们），
# 本页必须仍然默认不勾、并带危险原因。曾经这里只查自己的 DANGEROUS 名单
# （userdata / oplusreserve2），nvram/persist/seccfg 会被默认勾选且只弹普通确认。

_SCATTER_ONE_TPL = """<?xml version="1.0" encoding="UTF-8"?>
<scatter>
  <partition_index name="SYS0">
    <partition_name>pgpt</partition_name>
    <file_name>NONE</file_name>
    <is_download>false</is_download>
    <linear_start_addr>0x0</linear_start_addr>
    <physical_start_addr>0x0</physical_start_addr>
    <partition_size>0x8000</partition_size>
    <region>UFS_LU2</region>
    <storage>HW_STORAGE_UFS</storage>
    <operation_type>INVISIBLE</operation_type>
    <is_reserved>false</is_reserved>
  </partition_index>
  <partition_index name="SYS1">
    <partition_name>sgpt</partition_name>
    <file_name>NONE</file_name>
    <is_download>false</is_download>
    <linear_start_addr>0xFFFF0000</linear_start_addr>
    <physical_start_addr>0xFFFF0000</physical_start_addr>
    <partition_size>0x8000</partition_size>
    <region>UFS_LU2</region>
    <storage>HW_STORAGE_UFS</storage>
    <operation_type>INVISIBLE</operation_type>
    <is_reserved>false</is_reserved>
  </partition_index>
  <partition_index name="SYS2">
    <partition_name>{name}</partition_name>
    <file_name>{name}.img</file_name>
    <is_download>true</is_download>
    <linear_start_addr>0x100000</linear_start_addr>
    <physical_start_addr>0x100000</physical_start_addr>
    <partition_size>0x1000000</partition_size>
    <region>UFS_LU2</region>
    <storage>HW_STORAGE_UFS</storage>
    <operation_type>UPDATE</operation_type>
    <is_reserved>false</is_reserved>
  </partition_index>
</scatter>
"""


def _one_partition_package(base, name):
    """合成一个只含 name 一个 is_download=true 分区的固件包。"""
    images = base / "IMAGES"
    images.mkdir(parents=True)
    (images / "scatter.xml").write_text(
        _SCATTER_ONE_TPL.format(name=name), encoding="utf-8")
    (images / ("%s.img" % name)).write_bytes(b"x" * 0x1000)
    return str(base)


def test_onecode_partition_marked_download_is_not_selected(tmp_path):
    # nvram/persist/seccfg 存一机一码数据：即使固件包声明 is_download=true，
    # 也必须默认不勾（用固件包版本覆盖 = 丢 IMEI/校准/防回滚计数）。
    for name in ("nvram", "persist", "seccfg", "misc"):
        items, _ = fp.build_plan(_one_partition_package(tmp_path / name, name),
                                 storage="ufs")
        it = next(i for i in items if i.name == name)
        assert it.danger, "%s 必须带危险原因" % name
        assert it.selected is False, "%s 不能默认勾选" % name


def test_bootchain_partition_marked_download_stays_selected(tmp_path):
    # 反向护栏：boot/lk/vbmeta 写错也开不了机，但刷固件包本来就要写它们。
    # 若把它们也默认不勾，"刷整包"就得逐条手勾，等于把主流程搞坏。
    for name in ("boot", "lk", "vbmeta"):
        items, _ = fp.build_plan(_one_partition_package(tmp_path / name, name),
                                 storage="ufs")
        it = next(i for i in items if i.name == name)
        assert not it.danger, "%s 不该在刷写页被默认排除" % name
        assert it.selected is True, name


def test_payload_items_mark_onecode_partitions_dangerous():
    items = fp.payload_items([
        {"partition_name": "nvram", "size_in_bytes": 0x1000},
        {"partition_name": "boot", "size_in_bytes": 0x1000},
    ])
    by = {i.name: i for i in items}
    assert by["nvram"].danger and by["nvram"].selected is False
    assert not by["boot"].danger and by["boot"].selected is True


# ---------------- preflight：设备侧真实容量（H2 回归）----------------
# FlashItem.size 是 scatter/payload 自己声明的值。换包、跨机型救砖时它可能比
# 本机分区大；只比它会放行，而引擎按设备分区扇区数写、超出部分静默截断。

def test_preflight_rejects_image_larger_than_device_partition(tmp_path):
    img = tmp_path / "boot.img"
    img.write_bytes(b"x" * 0x2000)
    it = fp.FlashItem("boot", str(img), 0x1000000, False, None, "", set())
    it.selected = True

    errors, _ = fp.preflight([it], device_sizes={"boot": 0x1000})
    assert any("设备分区容量" in e for e in errors), errors


def test_preflight_allows_image_within_device_capacity(tmp_path):
    img = tmp_path / "boot.img"
    img.write_bytes(b"x" * 0x800)
    it = fp.FlashItem("boot", str(img), 0x1000, False, None, "", set())
    it.selected = True

    errors, _ = fp.preflight([it], device_sizes={"boot": 0x1000})
    assert not errors, errors
