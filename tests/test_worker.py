# -*- coding: utf-8 -*-
"""ui.worker 协议缓冲的单测（不启动子进程、不需要 QApplication）。

server 的输出靠 @@MTKFLASH_*@@ marker 分段；不在 RE_MTKFLASH 里的 marker
（如 @@MTKFLASH_ERROR@@）会被 _consume 暂存在 _buffer 里。收尾时必须能
flush 出来，否则进程退出/被强杀时最后几行日志（往往正是失败原因）会丢。
"""
from ui.worker import MtkServerSession


def _session():
    s = MtkServerSession([], kind="connect")
    out = []
    s.line.connect(out.append)
    return s, out


def test_unmatched_marker_is_buffered_not_lost():
    s, out = _session()
    s._consume("line1\n@@MTKFLASH_ERROR@@ boom@@\n")
    assert out == ["line1\n"]
    assert "@@MTKFLASH_ERROR@@" in s._buffer


def test_flush_buffer_emits_pending_text():
    s, out = _session()
    s._buffer = "tail without marker\n"
    s._flush_buffer()
    assert out == ["tail without marker\n"]
    assert s._buffer == ""


def test_flush_buffer_is_noop_when_empty():
    s, out = _session()
    s._flush_buffer()
    assert out == []
