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


def test_queued_command_gets_a_done_when_the_session_exits(monkeypatch, tmp_path):
    """命令入队后进程就退出：那条命令必须收到 done，否则 busy 永久卡住。

    命令只有在被取出来写进 stdin 之后才会有 _current，也才会在 END 时发 done。
    进程恰好在 submit() 之后、循环取队列之前退出时，主窗口的 busy 会一直挂着，
    界面停在"操作中"（只能靠点"停止"恢复）。
    """
    import sys
    from ui import worker as worker_mod

    monkeypatch.setattr(worker_mod.config, "DIR_LOG", str(tmp_path))
    # 子进程立刻退出（不打印 READY），入队的命令留在队列里没人取
    monkeypatch.setattr(worker_mod, "build_command",
                        lambda args: [sys.executable, "-c", "pass"])

    s = MtkServerSession([], kind="connect")
    got = []
    s.done.connect(lambda rc, text, timed_out: got.append((rc, timed_out)))
    s.submit(["printgpt"], 5)

    s.run()                      # 同步跑（不 start()），省掉线程

    assert got == [(-1, False)], got
    assert s._cmdq.empty()
