# -*- coding: utf-8 -*-
"""DaServerProtocol 的单测（引擎侧 JSON 行协议，不碰设备）。

worker 侧的同款协议由 tests/test_worker.py 覆盖；这里锁引擎侧的收发格式，
两边必须一致。
"""
import io
import json

from mtkclient.Library.da_server import DaServerProtocol

_PREFIX = "@@MTKFLASH@@"


def _proto(lines):
    out = io.StringIO()
    p = DaServerProtocol(stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out)
    return p, out


def _messages(out):
    return [json.loads(line[len(_PREFIX):]) for line in out.getvalue().splitlines()]


def test_send_writes_prefixed_json_line():
    p, out = _proto([])
    p.send("end", id=3, rc=0)
    line = out.getvalue()
    assert line.startswith(_PREFIX) and line.endswith("\n")
    assert _messages(out) == [{"type": "end", "id": 3, "rc": 0}]


def test_requests_skips_blank_invalid_and_stops_at_quit():
    p, _ = _proto([
        "",
        "not json",
        '{"id": 1, "args": ["printgpt"]}',
        '{"id": 2, "args": []}',
        "quit",
        '{"id": 3, "args": ["x"]}',
    ])
    assert list(p.requests()) == [(1, ["printgpt"]), (2, [])]


def test_serve_wraps_command_with_begin_and_end():
    p, out = _proto(['{"id": 5, "args": ["printgpt"]}'])
    seen = []
    p.serve(lambda argv: seen.append(argv) or 0)
    assert seen == [["printgpt"]]
    assert _messages(out) == [
        {"type": "begin", "id": 5},
        {"type": "end", "id": 5, "rc": 0},
    ]


def test_serve_reports_error_and_rc_1_on_exception():
    p, out = _proto(['{"id": 5, "args": ["x"]}'])

    def boom(argv):
        raise RuntimeError("bad command")

    p.serve(boom)
    assert _messages(out) == [
        {"type": "begin", "id": 5},
        {"type": "error", "message": "bad command"},
        {"type": "end", "id": 5, "rc": 1},
    ]


def test_serve_treats_system_exit_as_return_code():
    p, out = _proto(['{"id": 5, "args": ["x"]}'])

    def usage(argv):
        raise SystemExit(2)

    p.serve(usage)
    assert _messages(out)[-1] == {"type": "end", "id": 5, "rc": 2}
