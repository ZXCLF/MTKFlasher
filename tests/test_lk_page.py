# -*- coding: utf-8 -*-
"""LK 修补页的离线回归（offscreen）。

只覆盖不弹窗、不碰设备的纯状态逻辑：勾选 → 类别位、输出路径推导、容器识别
文案、命中表的状态映射，以及"缺输入/缺勾选/用户取消"时不启动后台任务。

真实修补由 tests/test_lk_patch.py 覆盖，这里只管页面的接线。
"""
import struct

import pytest

pytest.importorskip("PySide6")

import lk_patch as lk


def _container(entries, total):
    """按 MTK 分区头布局合成镜像，供识别用例使用。"""
    img = bytearray(total)
    for name, off, size in entries:
        struct.pack_into("<I", img, off, lk.MTK_MAGIC)
        struct.pack_into("<I", img, off + 4, size)
        struct.pack_into("<I", img, off + 0x34, 0x200)
        raw = name.encode("utf-8")
        img[off + 8:off + 8 + len(raw)] = raw
    return img


def test_categories_map_to_script_bits(win):
    page = win.tab_lk
    page.chk_lock.setChecked(True)
    page.chk_orange.setChecked(False)
    page.chk_wp.setChecked(False)
    assert page._cats() == 1

    page.chk_orange.setChecked(True)
    assert page._cats() == 3

    page.chk_wp.setChecked(True)
    # 第三项是 8 不是 4：脚本里位 4（值 3 之后那个）没有含义
    assert page._cats() == 11

    for c in (page.chk_lock, page.chk_orange, page.chk_wp):
        c.setChecked(False)
    assert page._cats() == 0


def test_out_path_defaults_to_input_dir(win, tmp_path):
    page = win.tab_lk
    page._img = str(tmp_path / "lk.img")
    page.in_out.setText("")
    assert page._out_path() == str(tmp_path / "lk_patched.img")

    page.in_out.setText(str(tmp_path / "out"))
    assert page._out_path() == str(tmp_path / "out" / "lk_patched.img")


def test_detect_reports_container_offsets(win, tmp_path):
    p = tmp_path / "lk.img"
    p.write_bytes(_container([("lk", 0x0, 0xE00), ("bl2_ext", 0x1000, 0xC00)], 0x2000))
    page = win.tab_lk
    page._img = str(p)
    page._detect_file()
    text = page.lbl_detect.text()
    assert "MTK 容器" in text
    assert "lk @ 0x200" in text
    assert "bl2_ext @ 0x1200" in text


def test_detect_without_bl2_says_it_will_skip(win, tmp_path):
    p = tmp_path / "lk.img"
    p.write_bytes(_container([("lk", 0x0, 0xE00)], 0x2000))
    page = win.tab_lk
    page._img = str(p)
    page._detect_file()
    assert "不含 bl2_ext" in page.lbl_detect.text()


def test_fill_maps_status_and_address(win):
    page = win.tab_lk
    page._fill([
        ("全局状态读取", "desc", 0x61B64, lk.PR_OK),
        ("锁定状态检查", "desc", 0x12744, lk.PR_ALREADY),
        ("bl2 安全校验", "desc", 0, lk.PR_SKIP),
        ("某修补项", "desc", 0, lk.PR_FAIL),
    ])
    assert page.table.rowCount() == 4
    assert [page.table.item(r, 0).text() for r in range(4)] == \
        ["已修补", "已存在", "跳过", "失败"]
    assert page.table.item(0, 2).text() == "0x61b64"
    assert page.table.item(2, 2).text() == "-"      # 地址 0 显示占位符


def test_patch_refuses_without_image(win, monkeypatch):
    import ui.pages.lk_page as lp
    calls = []
    monkeypatch.setattr(lp, "notify_warning", lambda *a, **k: calls.append(a))
    page = win.tab_lk
    page._img = ""
    page._patch()
    assert calls, "没选镜像时要提示，而不是直接跑"
    assert page._worker is None


def test_patch_refuses_without_category(win, monkeypatch, tmp_path):
    import ui.pages.lk_page as lp
    calls = []
    monkeypatch.setattr(lp, "notify_warning", lambda *a, **k: calls.append(a))
    page = win.tab_lk
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    page._img = str(img)
    for c in (page.chk_lock, page.chk_orange, page.chk_wp):
        c.setChecked(False)
    page._patch()
    assert calls, "一项都没勾时不能生成一个什么都没改的镜像"
    assert page._worker is None


def test_patch_cancel_does_not_start_worker(win, monkeypatch, tmp_path):
    import ui.pages.lk_page as lp
    monkeypatch.setattr(lp, "confirm", lambda *a, **k: False)
    page = win.tab_lk
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    page._img = str(img)
    page.in_out.setText(str(tmp_path))
    page.chk_lock.setChecked(True)
    page._patch()
    assert page._worker is None
    assert not (tmp_path / "lk_patched.img").exists()
