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
