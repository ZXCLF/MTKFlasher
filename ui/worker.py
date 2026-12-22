# -*- coding: utf-8 -*-
"""mtkclient 子进程封装（UI 2.0）。

界面只和 MtkServerSession 打交道。它把子进程的原始输出解析成结构化信号
（用 session.Session 解析）：
    line      原始输出流（含 ANSI，界面层负责清洗显示）
    progress  解析出的百分比
    done      (returncode, 完整输出, 是否超时)

MtkServerSession（常驻 server）
    起一个 `mtk.py server` 子进程，只做一次 connect + configure_da，之后每条
    命令通过 stdin（`cid\\t<args>`）复用同一 DA 会话。避免逐分区/逐步骤反复
    握手（握手慢且易卡死）。用 submit(args, timeout) 排队命令，子进程用
    @@MTKFLASH_*(...)@@ marker 包裹每条命令的输出边界，END 时发出 done。
"""
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QThread, Signal

from . import config, session as sess
from .util import PCT_RE

MAX_COMMAND_TEXT = 64 * 1024   # 单条命令回传给 GUI 的文本上限


def build_command(args):
    """源码运行：python <root>/mtk.py <args>；冻结：exe --mtk <args>。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--mtk"] + list(args)
    return [sys.executable, config.MTK_PY] + list(args)


# marker 正则：@@MTKFLASH_(READY|FATAL|BEGIN|END)(payload)@@
# ERROR 不在 alternation 里——它作为普通文本转发到日志，rc 由随后的 END 携带。
RE_MTKFLASH = re.compile(r"@@MTKFLASH_(READY|FATAL|BEGIN|END|STORAGE)([^@]*)@@")


class MtkServerSession(QThread):
    """常驻 mtkclient server 会话（一次握手，多命令复用同一 DA）。

    首次启动 `mtk.py server` 子进程：只做一次 connect + configure_da，
    之后每条命令通过 stdin 写入（`cid\\t<args>`），复用同一 DA 会话，
    避免每个分区/每步都重新握手（握手慢且易卡死）。

    对外接口：line / progress / done(rc, text, timed_out)。
    用 submit(args, timeout) 排队命令；done 在该命令 END 时发出。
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
        # 落盘到日志文件。此前只 emit line 信号更新 GUI，日志文件只有 run() 写的
        # "$ ... server" 一行，排查问题时没有任何命令输入输出可看。
        # buffering=1 行缓冲，每行即刷。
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

    def _consume(self, chunk):
        self._buffer += chunk
        # 保留可能是半个 marker 的尾部，避免破坏 @@MTKFLASH_...@@。
        while True:
            m = RE_MTKFLASH.search(self._buffer)
            if not m:
                cut = self._buffer.rfind("@@MTKFLASH_")
                if cut >= 0:
                    # 可能是被拆开的 marker，先输出前面，后面继续等。
                    self._emit_text(self._buffer[:cut])
                    self._buffer = self._buffer[cut:]
                else:
                    self._emit_text(self._buffer)
                    self._buffer = ""
                break
            self._emit_text(self._buffer[:m.start()])
            kind = m.group(1)
            payload = m.group(2).strip()
            self._buffer = self._buffer[m.end():]
            if kind == "READY":
                self._ready = True
                continue
            if kind == "STORAGE":
                # payload: "<flashtype> <pagesize_hex> [boot1_hex boot2_hex]"；
                # 后两个是 DA 探测的 boot 区容量，旧 server 只发前两个也兼容。
                # UFS 扇区=block_size（4096/512），EMMC 固定 512，其它按 512。
                parts = payload.split()
                ft = parts[0].lower() if parts else ""
                try:
                    ps = int(parts[1], 16) if len(parts) > 1 else 0
                    b1 = int(parts[2], 16) if len(parts) > 2 else 0
                    b2 = int(parts[3], 16) if len(parts) > 3 else 0
                except Exception:
                    ps = b1 = b2 = 0
                if ft == "ufs":
                    sector = ps if ps in (512, 4096) else 4096
                else:
                    sector = 512
                if ft:
                    self.storage.emit(ft, sector)
                if b1 or b2:
                    self.boot_sizes.emit(b1, b2)
                continue
            if kind == "FATAL":
                self._emit_text("\n[SERVER] " + payload + "\n")
                if self._current is not None:
                    self._flush_current(-1, False)
                else:
                    self.done.emit(-1, payload, False)
                continue
            if kind == "BEGIN":
                deadline = self._current.get("deadline") if self._current else None
                self._current = {"id": payload, "text": [], "size": 0,
                                 "deadline": deadline}
                continue
            if kind == "END":
                parts = payload.split()
                end_id = parts[0] if parts else ""
                try:
                    rc = int(parts[1]) if len(parts) > 1 else -1
                except ValueError:
                    rc = -1
                if self._current and str(self._current["id"]) == end_id:
                    text = "".join(self._current["text"])
                    self._current = None
                    self.done.emit(rc, text, False)
                elif self._current is not None:
                    # cid 对不上：协议错位（marker 被日志污染、BEGIN/END 交错）。
                    # 不能静默丢弃——否则这条命令永远等不到 done，主窗口的 busy
                    # 一直挂着，界面停在"操作中"直到 COMMAND_TIMEOUT_S（4 小时）。
                    # 按失败收尾，把两个 cid 写进日志便于排查。
                    self._emit_text(
                        "\n[SERVER] 协议错位：END cid=%r 与在途命令 cid=%r 不符\n"
                        % (end_id, self._current["id"]))
                    self._flush_current(-1, False)
                # _current 为 None 时是无在途命令的 END（重复 marker，或 FATAL
                # 已经 flush 过）：忽略，否则会多发一个 done。
                continue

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

        命令只在被取出来写入 stdin 之后才会有 _current，也才会在 END 时发 done。
        若进程恰在 submit() 之后、循环取队列之前退出（reader 读到 EOF 直接 break），
        这些命令永远等不到 done，主窗口的 busy 会一直挂着、界面停在"操作中"。
        中止路径由 abort() 自己复位 busy，这里多发的 done 在 _aborting 时会被忽略。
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

        q = queue.Queue()

        def reader():
            try:
                while True:
                    b = self.proc.stdout.read(4096)
                    if not b:
                        break
                    q.put(b)
            except Exception:
                pass
            q.put(None)

        threading.Thread(target=reader, daemon=True).start()

        while not self._stop:
            try:
                b = q.get(timeout=0.05)
            except queue.Empty:
                b = b""
            if b is None:
                self._flush_current(-1, False)
                break
            if b:
                try:
                    self._consume(b.decode("utf-8", "replace"))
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
                # shlex.join 只接受 str；args 由 GUI 组装，这里按契约兜底转换。
                line = "%s\t%s\n" % (cid, shlex.join([str(a) for a in args]))
                try:
                    self.proc.stdin.write(line.encode("utf-8"))
                    self.proc.stdin.flush()
                    self._current = {"id": str(cid), "text": [], "size": 0,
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
        # marker（如 @@MTKFLASH_ERROR@@ 不在 RE_MTKFLASH 里，会一直留在
        # _buffer 中），不 flush 就会丢掉最关键的失败原因。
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
