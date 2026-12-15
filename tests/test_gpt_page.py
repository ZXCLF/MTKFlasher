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
