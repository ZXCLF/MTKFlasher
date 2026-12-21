# -*- coding: utf-8 -*-
"""分区表页的读写护栏（offscreen，不连接设备）。

  - 单分区写没有 preflight，镜像超分区必须在提交前拒绝；
  - 读取输出文件名来自设备 GPT，必须清洗（防 ../ 路径穿越）。
"""
import os

import pytest

import ui.pages.partitions as partitions_page

pytest.importorskip("PySide6")


def test_write_refuses_oversized_image(win, tmp_path, monkeypatch):
    page = win.tab_part
    page.meta = {"misc": {"offset": 0, "size": 0x1000, "type": ""}}
    img = tmp_path / "misc.img"
    img.write_bytes(b"x" * 0x2000)
    calls, errors = [], []

    monkeypatch.setattr(page, "selected", lambda: ["misc"])
    monkeypatch.setattr(partitions_page.theme, "file_dialog",
                        lambda *a, **k: (True, str(img), ""))
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))
    monkeypatch.setattr(win, "run_command",
                        lambda *a, **k: calls.append(a))

    page._write_selected()

    assert calls == []
    assert errors and "超过分区" in errors[0]


def test_read_sanitizes_output_name(win, tmp_path, monkeypatch):
    page = win.tab_part
    page.meta = {"a/../../evil": {"offset": 0, "size": 0x1000, "type": ""}}
    page.in_outdir.setText(str(tmp_path))
    captured = []

    monkeypatch.setattr(page, "selected", lambda: ["a/../../evil"])
    monkeypatch.setattr(page, "_confirm_factory", lambda sel: True)
    monkeypatch.setattr(win, "run_sequence",
                        lambda steps, label, **k: captured.append(steps))

    page._read_selected()

    out_path = captured[0][0][0][2]
    assert os.path.dirname(out_path) == str(tmp_path)
    assert "/" not in os.path.basename(out_path)


# ---------------- sparse 镜像硬拦 ----------------
# sparse 镜像写进分区的是稀疏头/块元数据而非真实数据，分区直接损坏。
# super 页与刷写页 preflight 都有这道拦截，本页的三个写入入口曾漏掉；
# 用户从 OTA/payload 里取的 boot.img 常常就是 sparse。

_SPARSE_BYTES = b"\x3a\xff\x26\xed" + b"\x00" * 0xFC


def test_write_refuses_sparse_image(win, tmp_path, monkeypatch):
    page = win.tab_part
    page.meta = {"boot_a": {"offset": 0, "size": 0x1000000, "type": ""}}
    img = tmp_path / "boot_a.img"
    img.write_bytes(_SPARSE_BYTES)
    calls, errors = [], []

    monkeypatch.setattr(page, "selected", lambda: ["boot_a"])
    monkeypatch.setattr(partitions_page.theme, "file_dialog",
                        lambda *a, **k: (True, str(img), ""))
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))
    monkeypatch.setattr(win, "run_command", lambda *a, **k: calls.append(a))

    page._write_selected()

    assert calls == []
    assert errors and "sparse" in errors[0]


def test_write_preloader_refuses_sparse_image(win, tmp_path, monkeypatch):
    page = win.tab_part
    page._active_slot = "_a"
    page.cmb_boot.setCurrentIndex(0)          # 自动（按激活槽）
    img = tmp_path / "preloader.bin"
    img.write_bytes(_SPARSE_BYTES)
    calls, errors = [], []

    monkeypatch.setattr(partitions_page.theme, "file_dialog",
                        lambda *a, **k: (True, str(img), ""))
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))
    monkeypatch.setattr(win, "run_command", lambda *a, **k: calls.append(a))

    page._write_preloader_active()

    assert calls == []
    assert errors and "sparse" in errors[0]


def test_slot_detection_refuses_after_a_failed_read(win, monkeypatch):
    """读 misc/para 失败时不能按半截文件判槽位（按错槽写 preloader = 变砖）。

    引擎读失败只打日志、rc 仍是 0，解析器现在会把它判失败并中止序列；
    这里保证中止后不会继续用盘上残留的半截 misc.bin。
    """
    page = win.tab_part
    page._active_slot = "_a"
    errors = []
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))

    page._slot_detected([(-2, "读 misc")])

    assert page._active_slot == ""
    assert errors and "槽位" in errors[0]


def test_streamed_partition_row_shows_real_size(win):
    """流式解析期间的行要显示真实偏移/大小/类型，并存入同形的 meta。"""
    page = win.tab_part
    page.meta = {}
    page.table.setRowCount(0)

    page.on_partition({"type": "partition", "name": "misc", "count": 1,
                       "offset": 0x40000, "size": 0x80000,
                       "part_type": "EFI_BASIC_DATA"})

    assert page.table.item(0, 2).text() == "0x40000"
    assert page.table.item(0, 3).text() == "512.00 KB"
    assert page.table.item(0, 4).text() == "EFI_BASIC_DATA"
    assert page.meta["misc"] == {"name": "misc", "offset": 0x40000,
                                 "size": 0x80000, "type": "EFI_BASIC_DATA"}
