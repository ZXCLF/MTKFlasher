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


def _slot_fixture(monkeypatch, tmp_path, misc_slot=None, para_slot=None):
    """把 DIR_READ 指到 tmp_path 并按需落盘 misc.bin / para.bin。

    文件要比 0x802 字节更长（_slot_detected 用 >0x802 判「不是半截」），
    槽位标志仍在偏移 0x800。
    """
    monkeypatch.setattr(partitions_page.config, "DIR_READ", str(tmp_path))
    monkeypatch.setattr(partitions_page.config, "ensure_dirs", lambda: None)
    if misc_slot:
        (tmp_path / "misc.bin").write_bytes(
            b"\x00" * 0x800 + misc_slot.encode() + b"\x00" * 4)
    if para_slot:
        (tmp_path / "para.bin").write_bytes(
            b"\x00" * 0x800 + para_slot.encode() + b"\x00" * 4)


def test_slot_detection_uses_misc_when_para_read_fails(win, monkeypatch, tmp_path):
    """misc 读成功、para 读失败（很多机型没有 para）时，必须用 misc 判出槽位。

    旧实现只要序列里有任意一步失败就整体判「检测失败」并清空激活槽，
    缺 para 的机型上 preloader 选槽完全不可用。
    """
    _slot_fixture(monkeypatch, tmp_path, misc_slot="_b")
    page = win.tab_part
    page._active_slot = ""
    errors, warnings = [], []
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))
    monkeypatch.setattr(partitions_page, "notify_warning",
                        lambda *a, **k: warnings.append(a[2]))

    page._slot_detected([(0, "读 misc"), (-2, "读 para")])

    assert errors == [], "para 失败不应报错"
    assert page._active_slot == "_b"
    assert warnings and "_b" in warnings[0]


def test_slot_detection_falls_back_to_para_when_misc_read_fails(win, monkeypatch,
                                                                tmp_path):
    """misc 读失败但 para 成功时，回退用 para 判槽。"""
    _slot_fixture(monkeypatch, tmp_path, para_slot="_a")
    page = win.tab_part
    page._active_slot = ""
    errors = []
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))
    monkeypatch.setattr(partitions_page, "notify_warning", lambda *a, **k: None)

    page._slot_detected([(-2, "读 misc"), (0, "读 para")])

    assert errors == []
    assert page._active_slot == "_a"


def test_slot_detection_reports_error_only_when_both_reads_fail(win, monkeypatch,
                                                                tmp_path):
    """两份都读失败才是真失败。"""
    _slot_fixture(monkeypatch, tmp_path)
    page = win.tab_part
    page._active_slot = "_a"
    errors = []
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))

    page._slot_detected([(-2, "读 misc"), (-2, "读 para")])

    assert page._active_slot == ""
    assert errors and "槽位" in errors[0]


def test_slot_detection_ignores_a_truncated_file_even_if_rc_is_zero(win, monkeypatch,
                                                                    tmp_path):
    """rc=0 但文件太短（半截）同样不可用，不能让随机字节判出槽位。"""
    _slot_fixture(monkeypatch, tmp_path)
    (tmp_path / "misc.bin").write_bytes(b"_b")        # 只有 2 字节
    page = win.tab_part
    page._active_slot = "_a"
    errors = []
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))

    page._slot_detected([(0, "读 misc"), (-2, "读 para")])

    assert page._active_slot == ""
    assert errors and "槽位" in errors[0]


def test_detect_slot_marks_both_steps_best_effort(win, monkeypatch):
    """两步都要 best_effort：否则 para 失败会中止序列，misc 的成功被白读。"""
    page = win.tab_part
    monkeypatch.setattr(partitions_page.config, "ensure_dirs", lambda: None)
    captured = []
    monkeypatch.setattr(win, "run_sequence",
                        lambda steps, label, **k: captured.append(steps))

    page._detect_slot()

    assert captured
    assert all(len(step) > 2 and step[2] for step in captured[0])


# ---------------- 切槽：本地改字节再写回 ----------------

def test_slot_switch_patches_the_flag_and_writes_it_back(win, tmp_path, monkeypatch):
    """读回 misc → 改 0x800 两字节 → 写回，且写回的是改过的内容。"""
    page = win.tab_part
    misc = tmp_path / "misc_switch.bin"
    misc.write_bytes(b"\x00" * 0x800 + b"_a" + b"\x00" * 0x100)
    page._slot_target = "_b"

    submitted = []
    monkeypatch.setattr(win, "run_command",
                        lambda args, **k: submitted.append(args) or True)
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: pytest.fail("不该报错：%s" % (a,)))
    monkeypatch.setattr(partitions_page, "notify_success", lambda *a, **k: None)

    page._slot_switch_write(str(misc), 0)

    assert misc.read_bytes()[0x800:0x802] == b"_b"
    assert submitted and submitted[0][:2] == ["w", "misc"]


def test_slot_switch_refuses_a_short_misc(win, tmp_path, monkeypatch):
    """misc 短于 0x802 时定位不到槽位标志，必须中止且不提交写命令。"""
    page = win.tab_part
    misc = tmp_path / "misc_switch.bin"
    misc.write_bytes(b"\x00" * 0x100)
    page._slot_target = "_b"

    errors = []
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))
    submitted = []
    monkeypatch.setattr(win, "run_command",
                        lambda args, **k: submitted.append(args) or True)

    page._slot_switch_write(str(misc), 0)

    assert submitted == [], "短文件不能写回设备"
    assert errors and "长度不足" in errors[0]


def test_slot_switch_does_not_touch_the_file_when_the_read_failed(win, tmp_path,
                                                                  monkeypatch):
    """读 misc 失败（rc!=0）时盘上是半截文件，不能改也不能写回。"""
    page = win.tab_part
    misc = tmp_path / "misc_switch.bin"
    misc.write_bytes(b"\x00" * 0x100)
    before = misc.read_bytes()

    errors = []
    monkeypatch.setattr(partitions_page, "notify_error",
                        lambda *a, **k: errors.append(a[2]))
    submitted = []
    monkeypatch.setattr(win, "run_command",
                        lambda args, **k: submitted.append(args) or True)

    page._slot_switch_write(str(misc), -2)

    assert misc.read_bytes() == before
    assert submitted == []
    assert errors and "读取 misc 失败" in errors[0]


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
