# -*- coding: utf-8 -*-
"""GPT 重建页的离线回归（offscreen，不连接设备）。

覆盖两条曾经必现的问题：
  - `_disk_bytes` 方法被同名 int 属性遮蔽，第二次生成抛 TypeError；
  - generate_gpt_images 未传 scatter 的 pgpt/sgpt 区域，SGPT 头部
    entries_lba 与 _sgpt_step 的写入偏移不一致。
"""
import os
import shutil
import struct

import pytest

import ui.pages.gpt_page as gpt_page
from ui import backup

pytest.importorskip("PySide6")


def _min_scatter(tmp_path):
    """最小 scatter 夹具（含 pgpt/sgpt/boot/seccfg）。"""
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "fixtures", "scatter_min.xml")
    dst = tmp_path / "scatter.xml"
    shutil.copy(src, dst)
    return str(dst)


@pytest.mark.parametrize("sector", [512, 4096])
def test_generate_twice_keeps_sgpt_geometry(win, tmp_path, monkeypatch,
                                            sector):
    monkeypatch.setattr(gpt_page.config, "WORK", str(tmp_path))
    page = win.tab_gpt
    page.in_xml.setText(_min_scatter(tmp_path))
    page.in_disk.setText(str(8 * 1024 ** 3))
    page._sector = sector

    page._generate()
    page._generate()                     # 第二次生成曾因属性遮蔽崩溃
    assert page.table.rowCount() > 0

    sgpt = (tmp_path / "gpt" / "SGPT.img").read_bytes()
    total = 8 * 1024 ** 3 // sector
    header = sgpt[-sector:-sector + 92]
    entry_lba = struct.unpack_from("<Q", header, 72)[0]
    write_start = backup.sgpt_offset(total, len(sgpt), sector) // sector
    assert entry_lba == write_start


# ---------------- 刷写前与设备实测容量交叉校验（M4 回归）----------------
# 越界检查是相对镜像自己声明的总 LBA 做的，镜像永远"自洽"：若「磁盘容量」
# 填错，布局就按错的总扇区数算出来，写进设备后分区表越界、设备无法启动。

def _generated_page(win, tmp_path, monkeypatch, disk_bytes, sector):
    monkeypatch.setattr(gpt_page.config, "WORK", str(tmp_path))
    page = win.tab_gpt
    page.in_xml.setText(_min_scatter(tmp_path))
    page.in_disk.setText(str(disk_bytes))
    page._sector = sector
    page._generate()
    assert page._has_images()
    return page


def test_flash_refuses_gpt_for_a_different_disk_capacity(win, tmp_path, monkeypatch):
    disk, sector = 8 * 1024 ** 3, 4096
    page = _generated_page(win, tmp_path, monkeypatch, disk, sector)
    errors = []
    monkeypatch.setattr(gpt_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))
    monkeypatch.setattr(page, "_confirm",
                        lambda *a, **k: pytest.fail("容量不一致时不该走到确认框"))
    monkeypatch.setitem(win.device_meta, "total_sectors", 0x1234)
    monkeypatch.setitem(win.device_meta, "sector_size", sector)
    try:
        page._flash()
    finally:
        win.device_meta.clear()

    assert errors and "总扇区" in errors[0]


def test_flash_accepts_gpt_matching_device_capacity(win, tmp_path, monkeypatch):
    disk, sector = 8 * 1024 ** 3, 4096
    page = _generated_page(win, tmp_path, monkeypatch, disk, sector)
    asked = []
    monkeypatch.setattr(page, "_confirm", lambda *a, **k: asked.append(a) or False)
    monkeypatch.setitem(win.device_meta, "total_sectors", disk // sector)
    monkeypatch.setitem(win.device_meta, "sector_size", sector)
    try:
        page._flash()
    finally:
        win.device_meta.clear()

    assert asked, "容量一致时应当走到确认框"


# ---------------- 按地址模式：parttype 必须是 "user" ----------------
# 引擎 storage.partitiontype_and_size 里 lu2 的含义随 DA 模式而变：
# XML DA 下 lu2 = UFS-LUA2（user 区），legacy DA 下 lu2 = BOOT2。
# 用别名会在 legacy DA 上把 PGPT 写进 boot2，GPT 没恢复、引导内容被覆盖。

@pytest.mark.parametrize("storage,sector", [("ufs", 4096), ("emmc", 512)])
def test_raw_flash_uses_user_parttype_not_lu_alias(win, tmp_path, monkeypatch,
                                                   storage, sector):
    disk = 8 * 1024 ** 3
    page = _generated_page(win, tmp_path, monkeypatch, disk, sector)
    page.cmb_storage.setCurrentText(storage)   # 会按存储类型重设 _sector
    assert page._sector == sector
    page.rb_raw.setChecked(True)
    monkeypatch.setattr(page, "_confirm", lambda *a, **k: True)
    monkeypatch.setitem(win.device_meta, "total_sectors", disk // sector)
    monkeypatch.setitem(win.device_meta, "sector_size", sector)
    captured = []
    monkeypatch.setattr(win, "run_sequence",
                        lambda steps, label, **k: captured.append(steps))
    try:
        page._flash()
    finally:
        win.device_meta.clear()
        page.rb_name.setChecked(True)

    assert captured, "应当提交刷写序列"
    args = captured[0][0][0]
    assert args[0] == "wo" and args[1] == "0x0"
    assert "--parttype" in args
    assert args[args.index("--parttype") + 1] == "user"
    assert not any(a in ("lu0", "lu1", "lu2", "lu3") for a in args)
