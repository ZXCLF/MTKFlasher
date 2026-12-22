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


# ---------------- END 的 cid 与在途命令不匹配 ----------------
# 曾静默丢弃：这条命令永远等不到 done，主窗口 busy 挂着，界面停在"操作中"
# 直到 COMMAND_TIMEOUT_S（4 小时）。

def _armed():
    """在途命令 cid=7 的会话（模拟 BEGIN 之后的状态）。"""
    s = MtkServerSession([], kind="connect")
    s._ready = True
    got = []
    s.done.connect(lambda rc, text, timed_out: got.append((rc, text, timed_out)))
    s._current = {"id": "7", "text": ["partial"], "size": 7, "deadline": None}
    return s, got


def test_mismatched_end_finishes_the_inflight_command_as_failed():
    s, got = _armed()

    s._consume("@@MTKFLASH_END 8 0@@")

    assert len(got) == 1, got
    rc, text, timed_out = got[0]
    assert rc == -1
    assert timed_out is False
    assert text.startswith("partial"), "已收到的输出要随失败一起交回"
    assert "协议错位" in text, "诊断信息随该命令的输出一起回传"
    assert s._current is None, "不能留下在途命令"


def test_mismatched_end_logs_both_cids():
    s, out = _armed()
    s.line.connect(out.append)

    s._consume("@@MTKFLASH_END 8 0@@")

    assert any("协议错位" in t and "'8'" in t and "'7'" in t for t in out), out


def test_matching_end_still_reports_the_engine_exit_code():
    s, got = _armed()

    s._consume("@@MTKFLASH_END 7 0@@")

    assert got == [(0, "partial", False)], got


def test_end_without_an_inflight_command_is_ignored():
    """无在途命令的 END（重复 marker / FATAL 已 flush）不能多发一个 done。"""
    s = MtkServerSession([], kind="connect")
    got = []
    s.done.connect(lambda rc, text, timed_out: got.append(rc))

    s._consume("@@MTKFLASH_END 3 0@@")

    assert got == []


def test_non_numeric_end_rc_does_not_raise():
    """rc 字段被日志污染时不能抛异常把整条会话打断。"""
    s, got = _armed()

    s._consume("@@MTKFLASH_END 7 abc@@")

    assert got and got[0][0] == -1
