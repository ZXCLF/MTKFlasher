# -*- coding: utf-8 -*-
"""mtkclient 子进程封装：常驻 server 会话。

界面只和 MtkServerSession 打交道。它把子进程的原始输出解析成结构化信号：
    line      原始输出流（含 ANSI，界面层负责清洗显示）
    progress  解析出的百分比
    device / partition / storage / boot_sizes  解析器派发的结构化事件
    done      (returncode, 完整输出, 是否超时)

MtkServerSession 起一个 `mtk.py server` 子进程，只做一次 connect + configure_da，
之后每条命令通过 stdin 复用同一 DA 会话，避免逐分区/逐步骤反复握手。

协议（GUI ↔ 引擎，均为 UTF-8 行）：
    命令   stdin 每行一个 JSON 对象：{"id": <int>, "args": [<str>, ...]}
    控制   stdout 里以 @@MTKFLASH@@ 开头的 JSON 行，其余文本一律视为日志：
        {"type": "ready"}                                      会话就绪
        {"type": "fatal", "message": "..."}                    启动失败
        {"type": "storage", "flashtype": "ufs", "page_size": 4096,
         "boot1": ..., "boot2": ...}                           DA 探测结果
        {"type": "begin", "id": <int>}                         命令开始
        {"type": "error", "message": "..."}                    命令内异常
        {"type": "end", "id": <int>, "rc": <int>}              命令结束
"""
import codecs
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QThread, Signal

from . import config, session as sess
from .util import PCT_RE

MAX_COMMAND_TEXT = 64 * 1024   # 单条命令回传给 GUI 的文本上限

_PROTO = "@@MTKFLASH@@"


def build_command(args):
    """源码运行：python <root>/mtk.py <args>；冻结：exe --mtk <args>。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--mtk"] + list(args)
    return [sys.executable, config.MTK_PY] + list(args)


def _partial_prefix_len(text, prefix):
    """text 末尾恰好是 prefix 前缀的最大长度（跨 chunk 的 marker 需要保留）。"""
    limit = min(len(text), len(prefix) - 1)
    for n in range(limit, 0, -1):
        if prefix.startswith(text[-n:]):
            return n
    return 0


class MtkServerSession(QThread):
    """常驻 mtkclient server 会话（一次握手，多命令复用同一 DA）。

    对外接口：line / progress / device / partition / storage / boot_sizes / done。
    用 submit(args, timeout) 排队命令；done 在该命令 end 时发出。
    """

    line = Signal(str)
    progress = Signal(int)
    device = Signal(dict)
    partition = Signal(dict)
    storage = Signal(str, int)   # (flashtype, sector_size) 从 DA 探测结果回填 GUI
    boot_sizes = Signal(int, int)  # boot1/boot2 硬件区实际容量（0 = 未探测到）
    done = Signal(int, str, bool)

    def __init__(self, base_args, kind="connect", parent=None):
        super().__init__(parent)
        self.base_args = list(base_args)
        self.kind = kind
        self.session = sess.Session(kind)   # 结构化解析（设备信息/分区表）
        self.proc = None
        self._stop = False
        self._cmdq = queue.Queue()
        self._cid = 0
        self._buffer = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._ready = False
        self._current = None
        self._start_deadline = None

    def submit(self, args, timeout):
        """排队一条命令（args 不含 --auth/--loader 等前缀，那些在 base_args）。"""
        self._cid += 1
        if not self._ready and self._start_deadline is None:
            self._start_deadline = time.time() + max(10, timeout)
        self._cmdq.put((self._cid, list(args), timeout))
        return self._cid

    def stop(self):
        self._stop = True

    def _kill_tree(self):
        proc = self.proc
        if proc is None:
            return
        try:
            if os.name == "nt":
                subprocess.call(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=config.CREATE_NO_WINDOW,
                                startupinfo=config.STARTUPINFO)
            else:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
        except Exception:
            pass

    def _emit_text(self, text):
        if not text:
            return
        # 落盘到日志文件（buffering=1 行缓冲，每行即刷）。
        if getattr(self, "_logf", None):
            try:
                self._logf.write(text)
            except Exception:
                pass
        if self._current is not None:
            cur = self._current
            cur["text"].append(text)
            cur["size"] += len(text)
            while cur["size"] > MAX_COMMAND_TEXT and len(cur["text"]) > 1:
                cur["size"] -= len(cur["text"].pop(0))
        self.line.emit(text)
        mm = PCT_RE.findall(text)
        if mm:
            try:
                self.progress.emit(int(mm[-1]))
            except Exception:
                pass
        # 喂结构化解析器，派发设备/分区事件。任何单个解析异常都不能杀死本线程。
        try:
            for ev in self.session.feed(text):
                self._dispatch(ev)
        except Exception:
            pass

    def _dispatch(self, ev):
        t = ev.get("type")
        if t == "device":
            self.device.emit({"field": ev["field"], "value": ev["value"]})
        elif t == "partition":
            self.partition.emit(ev)
        # step/progress 事件由上方 progress/line 处理，这里不重复派发

    # ---------- 协议解析
    def _consume(self, chunk):
        self._buffer += chunk
        while True:
            start = self._buffer.find(_PROTO)
            if start < 0:
                keep = _partial_prefix_len(self._buffer, _PROTO)
                cut = len(self._buffer) - keep
                self._emit_text(self._buffer[:cut])
                self._buffer = self._buffer[cut:]
                return
            end = self._buffer.find("\n", start + len(_PROTO))
            if end < 0:
                # 控制行还没收完（跨 chunk）：先把前面的日志吐出去，剩下的留着。
                self._emit_text(self._buffer[:start])
                self._buffer = self._buffer[start:]
                return
            self._emit_text(self._buffer[:start])
            body = self._buffer[start + len(_PROTO):end]
            self._buffer = self._buffer[end + 1:]
            self._handle_control(body)

    def _handle_control(self, body):
        try:
            message = json.loads(body)
        except Exception:
            message = None
        if not isinstance(message, dict):
            # 不是合法控制消息（日志里恰好出现 marker）：按原文吐回日志。
            self._emit_text(_PROTO + body + "\n")
            return
        kind = message.get("type")
        if kind == "ready":
            self._ready = True
        elif kind == "fatal":
            text = str(message.get("message", ""))
            self._emit_text("\n[SERVER] " + text + "\n")
            if self._current is not None:
                self._flush_current(-1, False)
            else:
                self.done.emit(-1, text, False)
        elif kind == "storage":
            self._on_storage(message)
        elif kind == "begin":
            deadline = self._current["deadline"] if self._current else None
            self._current = {"id": message.get("id"), "text": [],
                             "size": 0, "deadline": deadline}
        elif kind == "error":
            self._emit_text(str(message.get("message", "")) + "\n")
        elif kind == "end":
            self._on_end(message)

    def _on_storage(self, message):
        flashtype = str(message.get("flashtype") or "").lower()
        try:
            page_size = int(message.get("page_size") or 0)
            boot1 = int(message.get("boot1") or 0)
            boot2 = int(message.get("boot2") or 0)
        except (TypeError, ValueError):
            page_size = boot1 = boot2 = 0
        # UFS 扇区=block_size（4096/512），EMMC 固定 512，其它按 512。
        if flashtype == "ufs":
            sector = page_size if page_size in (512, 4096) else 4096
        else:
            sector = 512
        if flashtype:
            self.storage.emit(flashtype, sector)
        if boot1 or boot2:
            self.boot_sizes.emit(boot1, boot2)

    def _on_end(self, message):
        end_id = message.get("id")
        try:
            rc = int(message.get("rc"))
        except (TypeError, ValueError):
            rc = -1
        current = self._current
        if current is None:
            # 无在途命令的 END（重复消息 / fatal 已 flush 过）：忽略，
            # 否则会多发一个 done。
            return
        if str(current["id"]) == str(end_id):
            self._current = None
            self.done.emit(rc, "".join(current["text"]), False)
            return
        # cid 对不上：协议错位。不能静默丢弃——否则这条命令永远等不到 done，
        # 主窗口 busy 一直挂着。按失败收尾，并把两个 cid 写进日志便于排查。
        self._emit_text(
            "\n[SERVER] 协议错位：END cid=%r 与在途命令 cid=%r 不符\n"
            % (end_id, current["id"]))
        self._flush_current(-1, False)

    def _flush_current(self, rc, timed_out):
        cur = self._current
        if cur is None:
            return
        self._current = None
        self.done.emit(rc, "".join(cur["text"]), timed_out)

    def _flush_buffer(self):
        """把 _buffer 里残留的文本吐出去（收尾时用，避免丢最后几行输出）。"""
        if self._buffer:
            text = self._buffer
            self._buffer = ""
            self._emit_text(text)

    def _drain_queue(self):
        """给队列里没被消费的命令补一个失败收尾。

        命令只在被取出来写入 stdin 之后才会有 _current，也才会在 end 时发 done。
        若进程恰在 submit() 之后、循环取队列之前退出，这些命令永远等不到 done，
        主窗口的 busy 会一直挂着。中止路径由 abort() 自己复位 busy，这里多发的
        done 在 _aborting 时会被忽略。
        """
        while True:
            try:
                self._cmdq.get_nowait()
            except queue.Empty:
                return
            self.done.emit(-1, "会话已退出，命令未执行", False)

    def run(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        config.ensure_dirs()
        self.log_path = os.path.join(
            config.DIR_LOG, time.strftime("server_%Y%m%d_%H%M%S.log"))
        try:
            self._logf = open(self.log_path, "w", encoding="utf-8", buffering=1)
            self._logf.write("$ %s server\n" % " ".join(build_command(self.base_args)))
        except Exception:
            self._logf = None
        try:
            self.proc = subprocess.Popen(
                build_command(self.base_args + ["server"]),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, cwd=config.ROOT, env=env,
                start_new_session=(os.name != "nt"),
                creationflags=config.CREATE_NO_WINDOW, startupinfo=config.STARTUPINFO,
            )
        except Exception as e:
            self.done.emit(-1, "启动常驻会话失败: %s" % e, False)
            return

        out_q = queue.Queue()

        def reader():
            try:
                while True:
                    b = self.proc.stdout.read(4096)
                    if not b:
                        break
                    out_q.put(b)
            except Exception:
                pass
            out_q.put(None)

        threading.Thread(target=reader, daemon=True).start()

        while not self._stop:
            try:
                b = out_q.get(timeout=0.05)
            except queue.Empty:
                b = b""
            if b is None:
                self._flush_current(-1, False)
                break
            if b:
                try:
                    self._consume(self._decoder.decode(b))
                except Exception as e:
                    # 协议解析失败不能让线程静默死掉，否则 UI 永远等不到 done。
                    self._emit_text("\n[SERVER] 协议解析失败: %s\n" % e)
                    self._flush_current(-1, False)
                    break

            # 未 READY：握手/DA 初始化超时则杀掉
            if not self._ready and self._start_deadline is not None:
                if time.time() > self._start_deadline:
                    self._kill_tree()
                    self.done.emit(-1, "常驻会话连接/DA 初始化超时", True)
                    break

            # READY 且空闲：取下一条命令写入 stdin
            if self._ready and self._current is None and not self._cmdq.empty():
                cid, args, timeout = self._cmdq.get()
                line = json.dumps({"id": cid, "args": [str(a) for a in args]})
                try:
                    self.proc.stdin.write((line + "\n").encode("utf-8"))
                    self.proc.stdin.flush()
                    self._current = {"id": cid, "text": [], "size": 0,
                                     "deadline": time.time() + timeout}
                except Exception as e:
                    self.done.emit(-1, "常驻会话写入失败: %s" % e, False)
                    break

            # 当前命令超时则杀掉
            if self._current is not None:
                deadline = self._current.get("deadline")
                if deadline is not None and time.time() > deadline:
                    self._kill_tree()
                    self._flush_current(-1, True)
                    break

        # 收尾前把残留缓冲吐出去：进程退出/被强杀时最后一段输出往往没有
        # 控制行收尾，不 flush 就会丢掉最关键的失败原因。
        self._flush_buffer()
        # 再给没被执行的命令补收尾，否则主窗口的 busy 永远不复位。
        self._drain_queue()

        # 收尾：关 stdin 请求优雅退出，短暂等待后强杀。必须确保子进程被回收、
        # 本 QThread 尽快结束——否则 closeEvent 里的 wait 会超时，窗口销毁时
        # 线程仍在运行，触发 "QThread: Destroyed while thread is still running"，
        # 且会遗留孤儿 mtk.py server 子进程（一直占着手机 DA）。
        try:
            if self.proc and self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=1)
            except Exception:
                pass
            if self.proc.poll() is None:
                self._kill_tree()
                try:
                    self.proc.wait(timeout=3)
                except Exception:
                    pass
        try:
            if getattr(self, "_logf", None):
                rc = self.proc.returncode if self.proc else -1
                self._logf.write("\n[server exit %s]\n" % rc)
                self._logf.close()
                self._logf = None
        except Exception:
            pass
