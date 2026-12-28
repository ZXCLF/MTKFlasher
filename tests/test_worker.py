# -*- coding: utf-8 -*-
"""ui.worker 协议的单测（不启动子进程、不需要 QApplication）。

server 的控制消息是 @@MTKFLASH@@ 开头的 JSON 行；没收到换行的控制行会暂存在
_buffer 里，收尾时必须能 flush 出来，否则进程退出/被强杀时最后几行日志
（往往正是失败原因）会丢。
"""
import json

from ui.worker import MtkServerSession


def _session():
    s = MtkServerSession([], kind="connect")
    out = []
    s.line.connect(out.append)
    return s, out


def _control(**fields):
    return "@@MTKFLASH@@" + json.dumps(fields) + "\n"


# ---------------- 缓冲 / 收尾 ----------------

def test_unterminated_control_line_is_buffered_until_flush():
    s, out = _session()
    s._consume('line1\n@@MTKFLASH@@{"type":"error","message":"boom"}')
    assert out == ["line1\n"]
    assert "@@MTKFLASH@@" in s._buffer
    s._flush_buffer()
    joined = "".join(out)
    assert "@@MTKFLASH@@" in joined and "boom" in joined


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


def test_plain_text_around_control_lines_is_forwarded():
    s, out = _session()
    s._consume("before\n" + _control(type="ready") + "after\n")
    assert "".join(out) == "before\nafter\n"
    assert s._ready is True


def test_invalid_control_json_is_forwarded_as_text():
    s, out = _session()
    s._consume("@@MTKFLASH@@not json\n")
    assert "@@MTKFLASH@@not json" in "".join(out)


# ---------------- 控制消息 ----------------

def test_fatal_message_reports_failure():
    s, out = _session()
    got = []
    s.done.connect(lambda rc, text, timed_out: got.append((rc, text, timed_out)))
    s._consume(_control(type="fatal", message="connect failed"))
    assert got == [(-1, "connect failed", False)]


def test_storage_message_emits_sector_and_boot_sizes():
    s = MtkServerSession([], kind="connect")
    got = []
    s.storage.connect(lambda ft, sector: got.append((ft, sector)))
    s.boot_sizes.connect(lambda b1, b2: got.append((b1, b2)))
    s._consume(_control(type="storage", flashtype="ufs", page_size=4096,
                        boot1=0x400000, boot2=0x800000))
    assert got == [("ufs", 4096), (0x400000, 0x800000)]


def test_storage_emmc_uses_512_sector():
    s = MtkServerSession([], kind="connect")
    got = []
    s.storage.connect(lambda ft, sector: got.append((ft, sector)))
    s._consume(_control(type="storage", flashtype="emmc", page_size=4096,
                        boot1=0, boot2=0))
    assert got == [("emmc", 512)]


def test_error_message_is_forwarded_as_log_text():
    s, out = _session()
    s._consume(_control(type="error", message="boom"))
    assert any("boom" in t for t in out)


# ---------------- 命令边界 ----------------

def test_queued_command_gets_a_done_when_the_session_exits(monkeypatch, tmp_path):
    """命令入队后进程就退出：那条命令必须收到 done，否则 busy 永久卡住。

    命令只有在被取出来写进 stdin 之后才会有 _current，也才会在 end 时发 done。
    进程恰好在 submit() 之后、循环取队列之前退出时，主窗口的 busy 会一直挂着，
    界面停在"操作中"（只能靠点"停止"恢复）。
    """
    import sys
    from ui import worker as worker_mod

    monkeypatch.setattr(worker_mod.config, "DIR_LOG", str(tmp_path))
    # 子进程立刻退出（不打印 ready），入队的命令留在队列里没人取
    monkeypatch.setattr(worker_mod, "build_command",
                        lambda args: [sys.executable, "-c", "pass"])

    s = MtkServerSession([], kind="connect")
    got = []
    s.done.connect(lambda rc, text, timed_out: got.append((rc, timed_out)))
    s.submit(["printgpt"], 5)

    s.run()                      # 同步跑（不 start()），省掉线程

    assert got == [(-1, False)], got
    assert s._cmdq.empty()


def _armed():
    """在途命令 cid=7 的会话（模拟 begin 之后的状态）。"""
    s = MtkServerSession([], kind="connect")
    s._ready = True
    got = []
    s.done.connect(lambda rc, text, timed_out: got.append((rc, text, timed_out)))
    s._current = {"id": "7", "text": ["partial"], "size": 7, "deadline": None}
    return s, got


def test_mismatched_end_finishes_the_inflight_command_as_failed():
    s, got = _armed()

    s._consume(_control(type="end", id=8, rc=0))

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

    s._consume(_control(type="end", id=8, rc=0))

    assert any("协议错位" in t and "8" in t and "7" in t for t in out), out


def test_matching_end_still_reports_the_engine_exit_code():
    s, got = _armed()

    s._consume(_control(type="end", id=7, rc=0))

    assert got == [(0, "partial", False)], got


def test_end_without_an_inflight_command_is_ignored():
    """无在途命令的 end（重复消息 / fatal 已 flush）不能多发一个 done。"""
    s = MtkServerSession([], kind="connect")
    got = []
    s.done.connect(lambda rc, text, timed_out: got.append(rc))

    s._consume(_control(type="end", id=3, rc=0))

    assert got == []


def test_non_numeric_end_rc_does_not_raise():
    """rc 字段被日志污染时不能抛异常把整条会话打断。"""
    s, got = _armed()

    s._consume(_control(type="end", id=7, rc="abc"))

    assert got and got[0][0] == -1


# ---------------- 端到端：命令以 JSON 行发出 ----------------

def test_command_is_sent_as_a_json_line(monkeypatch, tmp_path):
    """命令参数原样以 JSON 数组发出，不经过 shlex 引号往返。"""
    import sys
    from ui import worker as worker_mod

    script = (
        "import json, sys\n"
        "sys.stdout.write('@@MTKFLASH@@' + json.dumps({'type': 'ready'}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "req = json.loads(sys.stdin.readline())\n"
        "sys.stdout.write('@@MTKFLASH@@' + json.dumps({'type': 'begin', 'id': req['id']}) + '\\n')\n"
        "sys.stdout.write('args ' + '|'.join(req['args']) + '\\n')\n"
        "sys.stdout.write('@@MTKFLASH@@' + json.dumps({'type': 'end', 'id': req['id'], 'rc': 0}) + '\\n')\n"
        "sys.stdout.flush()\n"
    )
    monkeypatch.setattr(worker_mod.config, "DIR_LOG", str(tmp_path))
    monkeypatch.setattr(worker_mod, "build_command",
                        lambda args: [sys.executable, "-c", script])

    s = MtkServerSession([], kind="connect")
    got = []
    s.done.connect(lambda rc, text, timed_out: got.append((rc, text, timed_out)))
    s.submit(["ro", "0x1000", "0x10", r"C:\My Files\out.bin"], 5)

    s.run()

    assert len(got) == 1, got
    rc, text, timed_out = got[0]
    assert rc == 0 and timed_out is False
    assert r"C:\My Files\out.bin" in text
