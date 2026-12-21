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
