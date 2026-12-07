# -*- coding: utf-8 -*-
"""ui.flash_plan 的集成测试。

用一份真实的 ColorOS MT6991 深刷包做 fixture（含 scatter.xml + 66 个镜像 +
super.img）。包路径通过环境变量 MTKFLASHER_PKG 指定；未设置或路径不存在时
相关测试 skip（不伪造数据，保证断言贴合真实 scatter/镜像）。
flash_plan 不碰设备、不碰 Qt，可完全离线测试。
"""
import os

import pytest

from ui import flash_plan as fp

PKG = os.environ.get("MTKFLASHER_PKG", "")

needs_pkg = pytest.mark.skipif(
    not os.path.isdir(PKG), reason="未设置 MTKFLASHER_PKG 或深刷包路径不存在")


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


@needs_pkg
def test_preflight_rejects_sparse_selected():
    from ui.flash_plan import FlashItem
    sparse = FlashItem("sparse_part", os.path.join(PKG, "IMAGES", "super.img"),
                       0x1000, True, None, "", set())
    sparse.selected = True
    errors, _ = fp.preflight([sparse])
    assert any("sparse" in e for e in errors)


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
