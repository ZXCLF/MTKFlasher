# -*- coding: utf-8 -*-
"""命令序列/收尾回调的失败语义（offscreen，不启动子进程）。

锁住两条曾经导致"假成功/静默停摆"的路径：
  - run_command 拒绝提交时序列必须自己收尾，不能留下 _seq；
  - 引擎 rc=0 但解析器判定失败（分区找不到/写失败）时，回调要收到失败码。
"""
import pytest

pytest.importorskip("PySide6")


def test_sequence_aborts_when_command_cannot_be_submitted(win, monkeypatch):
    done = []
    monkeypatch.setattr(win, "run_command", lambda *a, **k: False)
    win.busy = False
    win._seq = None

    win.run_sequence([(["x"], "s1")], "测试序列", done=done.append)

    assert done == [[]]
    assert win._seq is None


def test_sequence_step_device_error_aborts(win):
    results = []
    win._seq = [(["x"], "s1")]
    win._seq_index = 1
    win._seq_total = 1
    win._seq_label = "测试序列"
    win._seq_kind = "write"
    win._seq_best_effort = False
    win._seq_results = []
    win._seq_done = results.append

    win._on_seq_step_done(win.RC_DEVICE_ERROR, False)

    assert results and results[0][0][0] == win.RC_DEVICE_ERROR
    assert win._seq is None


def test_srv_done_maps_parser_failure_to_device_error(win, monkeypatch):
    class _Parser:
        failed = True
        partition_meta = {}
        sector_size = 0
        disk_size = 0
        errors = []

    got = []
    monkeypatch.setattr(win, "_srv_session", None)
    monkeypatch.setattr(win, "_active_parser", _Parser())
    monkeypatch.setattr(win, "_after_command", lambda *a, **k: None)
    monkeypatch.setattr(win, "_srv_cb", lambda rc, timed_out: got.append(rc))
    monkeypatch.setattr(win, "busy", True)
    win._aborting = False

    win._on_srv_done(0, "", False)

    assert got == [win.RC_DEVICE_ERROR]
