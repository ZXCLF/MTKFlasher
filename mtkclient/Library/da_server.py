# -*- coding: utf-8 -*-
"""常驻 DA 会话（GUI 复用同一 DA）的 stdin/stdout 协议，JSON 行。

本模块不导入设备代码，便于单独测试。
"""
import json
import sys


class DaServerProtocol:
    """常驻 DA 会话（GUI 复用同一 DA）的 stdin/stdout 协议，JSON 行。

    命令：stdin 每行 {"id": n, "args": [...]}；控制：stdout 每行
    "@@MTKFLASH@@" + JSON，其余文本是日志。
    """
    PREFIX = "@@MTKFLASH@@"

    def __init__(self, stdin=None, stdout=None):
        self._stdin = sys.stdin if stdin is None else stdin
        self._stdout = sys.stdout if stdout is None else stdout

    def send(self, kind, **fields):
        message = {"type": kind}
        message.update(fields)
        self._stdout.write(self.PREFIX + json.dumps(message) + "\n")
        self._stdout.flush()

    def requests(self):
        for raw in self._stdin:
            line = raw.strip()
            if not line:
                continue
            if line == "quit":
                return
            try:
                request = json.loads(line)
                cid = request["id"]
                argv = [str(arg) for arg in (request.get("args") or [])]
            except Exception:
                continue
            yield cid, argv

    def serve(self, run_one):
        """逐条执行命令：begin → run_one(argv) → end；异常时补 error 并置 rc=1。"""
        for cid, argv in self.requests():
            self.send("begin", id=cid)
            rc = 0
            try:
                rc = int(run_one(argv) or 0)
            except SystemExit as e:
                rc = int(e.code or 0)
            except Exception as e:
                self.send("error", message=str(e))
                rc = 1
            self.send("end", id=cid, rc=rc)
