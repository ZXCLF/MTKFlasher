# -*- coding: utf-8 -*-
"""Super 重组页：调用 oplus_super_packer 把固件包里的逻辑分区镜像合成为 super.img。

为什么独立成页：
    super 合成是纯本地、耗时长（十几个 GB 级 sparse 展开 + lpmake 组装）、流程自洽的
    操作，不碰设备、不走 mtkclient server。独立成 tab 边界清晰，也方便放独立的进度/日志。

实现方式（子进程调用）：
    直接 `python oplus_super_packer.py --path <固件包> ...` 起子进程，流式读它的 stdout
    进日志区；其中 `@@SUPER@@<percent>\t<text>` 进度行驱动主窗口的全局进度条。
    工具自己负责解析 super_def.json、sparse→raw 展开、lpmake 组装、Virtual A/B
    和 super_meta 校验。
    工具及其自带的 partition_tools_linux(lpmake/simg2img) 位于 MTKFlasher 同级的
    oplus_super_packer/ 目录，binpath 由工具按自身位置自动解析，无需我们传。

合成完成后可选「刷写 super 到设备」，走主窗口的 run_command（w super <img>，二次确认）。
"""
import codecs
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QHeaderView, QTableWidgetItem, QVBoxLayout,
    QWidget, QAbstractItemView,
)
from ..fluent import (
    PushButton, PrimaryPushButton, LineEdit, CheckBox, ComboBox, TableWidget,
    RadioButton, confirm, notify_warning, notify_error, notify_success,
    Card, BodyLabel, HintCard, ToolTipFilter, ToolTipPosition, FlowLayout,
)

from .. import config, theme
from ..util import ANSI_RE, hsize
from ..sparse import is_sparse

# 去掉 colorama/ANSI 转义，界面日志只显示纯文本

# oplus_super_packer 已 vendored 进 MTKFlasher（RES/oplus_super_packer，RES=源码根或
# 打包后的 _internal），含跨平台 partition_tools（Win）/ partition_tools_linux（lpmake/simg2img 等）。
SUPER_PACKER_DIR = config.SUPER_PACKER_DIR
SUPER_PACKER_PY = config.SUPER_PACKER_PY

# done 回传给页面的完整输出只留尾部：lpmake 日志可能很长，不能整段常驻内存
MAX_OUTPUT_TEXT = 64 * 1024
SUPER_PROGRESS_PREFIX = "@@SUPER@@"


class SuperPackerWorker(QThread):
    """运行 oplus_super_packer.py 的本地子进程（不碰设备、不走 mtk server）。

    子进程输出按块读入、增量 UTF-8 解码后转成 line 信号；done 带上退出码、
    尾部输出（最多 MAX_OUTPUT_TEXT 字符）和是否超时。`@@SUPER@@` 进度行
    解析成 progress 信号，不进入日志。
    """

    line = Signal(str)
    progress = Signal(int, str)   # (percent, 文本)；percent=-1 表示不确定进度
    done = Signal(int, str, bool)   # (returncode, 完整输出, 是否超时)

    def __init__(self, args, cwd, timeout=7200, parent=None):
        super().__init__(parent)
        self.args = list(args)
        self.cwd = cwd
        self.timeout = timeout
        self._abort = False
        self.proc = None

    def stop(self):
        """请求中止：主循环下一轮检测到标志后杀进程树。"""
        self._abort = True

    def _command(self):
        """工具路径 + 参数；冻结环境没有随包 python 时用本 exe 的 --super 入口。"""
        cmd = [config.PYTHON_EXE, SUPER_PACKER_PY] + self.args
        if getattr(sys, "frozen", False) and not os.path.isfile(config.PYTHON_EXE):
            cmd = [sys.executable, "--super"] + self.args
        return cmd

    def _kill_tree(self):
        proc = self.proc
        if proc is None:
            return
        try:
            if sys.platform == "win32":
                subprocess.call(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
            else:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.terminate()
        except Exception:
            pass

    def run(self):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        try:
            self.proc = subprocess.Popen(
                self._command(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                cwd=self.cwd, env=env,
                start_new_session=(os.name != "nt"),
                creationflags=config.CREATE_NO_WINDOW,
                startupinfo=config.STARTUPINFO,
            )
        except Exception as exc:
            self.done.emit(-1, "启动失败: %s" % exc, False)
            return

        tail = deque()
        tail_size = 0
        eof = threading.Event()

        def pump():
            nonlocal tail_size
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            buf = ""

            def handle_line(line):
                nonlocal tail_size
                if line.startswith(SUPER_PROGRESS_PREFIX):
                    payload = line[len(SUPER_PROGRESS_PREFIX):].rstrip("\r\n")
                    pct_s, _sep, text = payload.partition("\t")
                    try:
                        pct = int(pct_s)
                    except ValueError:
                        return
                    self.progress.emit(pct, text.strip())
                    return
                tail.append(line)
                tail_size += len(line)
                while tail_size > MAX_OUTPUT_TEXT and len(tail) > 1:
                    tail_size -= len(tail.popleft())
                self.line.emit(ANSI_RE.sub("", line))

            try:
                while True:
                    raw = self.proc.stdout.read(4096)
                    if not raw:
                        break
                    text = decoder.decode(raw)
                    if not text:
                        continue
                    buf += text
                    while True:
                        idx = buf.find("\n")
                        if idx < 0:
                            break
                        line = buf[:idx + 1]
                        buf = buf[idx + 1:]
                        handle_line(line)
                if buf:
                    handle_line(buf)
            except Exception:
                pass
            finally:
                eof.set()

        threading.Thread(target=pump, daemon=True).start()

        deadline = time.monotonic() + self.timeout
        timed_out = False
        while not eof.wait(0.1):
            if self._abort:
                break
            if time.monotonic() > deadline:
                timed_out = True
                break
        if self._abort or timed_out:
            self._kill_tree()
        # 等读取线程把管道里剩余的输出读完，done 才是完整输出。
        eof.wait(5)
        try:
            self.proc.wait(timeout=5)
        except Exception:
            pass
        rc = self.proc.returncode if self.proc.returncode is not None else -1
        if timed_out:
            rc = -1
        if self._abort:
            self.line.emit("\n[已中止]\n")
        elif timed_out:
            self.line.emit("\n[超时]\n")
        self.done.emit(rc, "".join(tail), timed_out)


class SuperPage(QWidget):
    """Super 重组页：调 oplus_super_packer 子进程把逻辑分区合成 super.img。"""

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._worker = None
        self._pack_cwd = None     # 合成子进程的工作目录（工具在 cwd 建 .temp）
        self._closing = False
        self._local_task = False  # 是否已占用主窗口的本地任务锁
        self._super_img = ""      # 最近一次合成/检测到的可用 super.img
        self._allowed = ""        # 最近一次 set_enabled 收到的权限集（判断可写）
        self._busy = False        # 是否正在合成
        self._build()

    # ---------------- UI
    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)

        v.addWidget(HintCard(
            "把 ColorOS/OPPO 固件包里散落的逻辑分区镜像（system/vendor/odm/my_* 等），"
            "按官方 super_def.json 布局合成为一个可刷写的 super.img。"
            "调用 oplus_super_packer（纯本地、不碰设备）。合成后可刷写到设备 super 分区。",
            level="info"))

        # ---- 输入：固件包目录
        gin = Card("固件包")
        g = gin.body
        r1 = QHBoxLayout()
        r1.addWidget(BodyLabel("固件包目录"))
        self.in_pkg = LineEdit()
        self.in_pkg.setPlaceholderText("选择含 META/super_def.*.json 的固件包目录")
        r1.addWidget(self.in_pkg, 1)
        b_pkg = PushButton("浏览…")
        b_pkg.clicked.connect(self._browse_pkg)
        r1.addWidget(b_pkg)
        g.addLayout(r1)

        # 检测结果提示
        self.lbl_detect = BodyLabel("未检测 super_def")
        self.lbl_detect.setWordWrap(True)
        g.addWidget(self.lbl_detect)
        b_detect = PushButton("解析 super_def")
        b_detect.clicked.connect(self._detect)
        g.addWidget(b_detect)
        v.addWidget(gin)

        # ---- 选项
        gopt = Card("合成选项")
        g = gopt.body
        bar = FlowLayout()
        bar.setHorizontalSpacing(15)
        bar.setVerticalSpacing(8)
        # 模式：domestic / fullota
        self.rb_dom = RadioButton("domestic（标准包）")
        self.rb_dom.setChecked(True)
        self.rb_full = RadioButton("fullota（完整 OTA）")
        bar.addWidget(BodyLabel("模式"))
        bar.addWidget(self.rb_dom)
        bar.addWidget(self.rb_full)
        g.addLayout(bar)

        r_ota = QHBoxLayout()
        r_ota.addWidget(BodyLabel("FULL_OTA 目录"))
        self.in_ota = LineEdit()
        self.in_ota.setPlaceholderText("fullota 模式下必填")
        r_ota.addWidget(self.in_ota, 1)
        b_ota = PushButton("浏览…")
        b_ota.clicked.connect(self._browse_ota)
        r_ota.addWidget(b_ota)
        g.addLayout(r_ota)

        bar2 = FlowLayout()
        bar2.setHorizontalSpacing(15)
        bar2.setVerticalSpacing(8)
        self.chk_vab = CheckBox("Virtual A/B")
        self.chk_vab.setChecked(True)
        self.chk_vab.installEventFilter(
            ToolTipFilter(self.chk_vab, showDelay=300, position=ToolTipPosition.TOP))
        self.chk_vab.setToolTip("lpmake --virtual-ab。OPPO 新机型基本都启用。")
        bar2.addWidget(self.chk_vab)
        bar2.addWidget(BodyLabel("metadata槽"))
        self.cmb_mslots = ComboBox()
        self.cmb_mslots.addItems(["2", "3"])
        self.cmb_mslots.setCurrentText("3")
        bar2.addWidget(self.cmb_mslots)
        self.chk_sparse = CheckBox("输出 sparse")
        self.chk_sparse.setToolTip("勾选则输出 sparse 格式 super.img（体积小，刷写前需再展开）。")
        self.chk_sparse.installEventFilter(
            ToolTipFilter(self.chk_sparse, showDelay=300, position=ToolTipPosition.TOP))
        bar2.addWidget(self.chk_sparse)
        self.chk_abab = CheckBox("ABAB 布局")
        self.chk_abab.setToolTip(
            "补缺失的 B 槽占位（super_def 已列 B 槽时无需勾选）。")
        self.chk_abab.installEventFilter(
            ToolTipFilter(self.chk_abab, showDelay=300, position=ToolTipPosition.TOP))
        bar2.addWidget(self.chk_abab)
        g.addLayout(bar2)

        # my_preload / my_company 覆盖
        r_pre = QHBoxLayout()
        r_pre.addWidget(BodyLabel("my_preload 覆盖"))
        self.in_preload = LineEdit()
        self.in_preload.setPlaceholderText("可选：替换 my_preload 镜像")
        r_pre.addWidget(self.in_preload, 1)
        b_pre = PushButton("浏览…")
        b_pre.clicked.connect(lambda: self._browse_out(self.in_preload, "选择 my_preload 镜像"))
        r_pre.addWidget(b_pre)
        g.addLayout(r_pre)
        r_com = QHBoxLayout()
        r_com.addWidget(BodyLabel("my_company 覆盖"))
        self.in_company = LineEdit()
        self.in_company.setPlaceholderText("可选：替换 my_company 镜像")
        r_com.addWidget(self.in_company, 1)
        b_com = PushButton("浏览…")
        b_com.clicked.connect(lambda: self._browse_out(self.in_company, "选择 my_company 镜像"))
        r_com.addWidget(b_com)
        g.addLayout(r_com)
        v.addWidget(gopt)

        # ---- super_def 分区清单
        self.table = TableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["分区", "组", "大小", "来源镜像"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setColumnWidth(0, 170)
        self.table.setColumnWidth(1, 90)
        self.table.setColumnWidth(2, 100)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setMinimumHeight(200)
        v.addWidget(self.table, 1)

        # ---- 输出 + 动作
        gout = Card("输出与合成")
        g = gout.body
        # 输出路径由工具固定（domestic → <包>/IMAGES/super.img；fullota → <OTA>/super.img），
        # 不支持自定义，故只读显示推算结果，避免用户误以为可改。
        r_out = QHBoxLayout()
        r_out.addWidget(BodyLabel("输出 super.img"))
        self.in_out = LineEdit()
        self.in_out.setReadOnly(True)
        self.in_out.setPlaceholderText("解析 super_def 后自动显示（由工具固定）")
        r_out.addWidget(self.in_out, 1)
        g.addLayout(r_out)

        btns = QHBoxLayout()
        btns.setSpacing(15)
        self.btn_pack = PrimaryPushButton("开始合成 super.img")
        self.btn_pack.clicked.connect(self._start_pack)
        btns.addWidget(self.btn_pack)
        self.btn_abort = PushButton("中止")
        self.btn_abort.clicked.connect(self._abort)
        self.btn_abort.setEnabled(False)
        btns.addWidget(self.btn_abort)
        self.btn_flash = PushButton("刷写 super 到设备…")
        self.btn_flash.setObjectName("danger")
        self.btn_flash.clicked.connect(self._flash_super)
        self.btn_flash.setEnabled(False)
        btns.addWidget(self.btn_flash)
        btns.addStretch(1)
        g.addLayout(btns)

        self.lbl_status = BodyLabel("就绪。")
        self.lbl_status.setWordWrap(True)
        g.addWidget(self.lbl_status, 1)
        v.addWidget(gout)

    # ---------------- 浏览
    def _browse_pkg(self):
        cur = self.in_pkg.text().strip() or config.WORK
        _ok, d = theme.file_dialog(self, "选择固件包目录", cur, mode="dir")
        if d:
            self.in_pkg.setText(d)
            self._detect()

    def _browse_ota(self):
        cur = self.in_ota.text().strip() or config.WORK
        _ok, d = theme.file_dialog(self, "选择 FULL_OTA 目录", cur, mode="dir")
        if d:
            self.in_ota.setText(d)

    def _browse_out(self, lineedit, title):
        cur = lineedit.text().strip() or config.WORK
        _ok, f, _filt = theme.file_dialog(self, title, cur, mode="open",
                                          name_filter="镜像 (*.img *.bin);;All (*)")
        if f:
            lineedit.setText(f)

    # ---------------- 解析 super_def
    def _find_super_def(self, pkg):
        """在固件包 META/ 下找 super_def.*.json，返回 (nv_id, 路径) 或 (None, None)。"""
        meta = os.path.join(pkg, "META")
        if not os.path.isdir(meta):
            return None, None
        cands = sorted(f for f in os.listdir(meta)
                       if f.startswith("super_def.") and f.endswith(".json"))
        if not cands:
            return None, None
        # 多个 nv_id 时取字典序最后一个（通常只有一个）
        pick = cands[-1]
        nv = pick[len("super_def."):-len(".json")]
        return nv, os.path.join(meta, pick)

    def _detect(self):
        pkg = self.in_pkg.text().strip()
        if not pkg or not os.path.isdir(pkg):
            notify_warning(self, "提示", "请先选择有效的固件包目录。")
            return
        nv, defpath = self._find_super_def(pkg)
        if not defpath:
            self.lbl_detect.setText("未找到 META/super_def.*.json——该包不含 super 合成元数据。")
            notify_warning(self, "提示", "未找到 super_def.json，无法合成 super。")
            return
        try:
            with open(defpath, "r", encoding="utf-8") as f:
                sd = json.load(f)
        except Exception as e:
            notify_error(self, "解析失败", "读取 super_def 出错：%s" % e)
            return
        dev = sd.get("super_device", {})
        parts = sd.get("partitions", [])
        a_cnt = sum(1 for p in parts if p.get("group_name", "").endswith("_a"))
        self.lbl_detect.setText(
            "✓ super_def.%s.json | super %.2f GB | %d 逻辑分区（_a:%d / _b:%d）| "
            "Virtual A/B 布局，B 槽留空由首启填充"
            % (nv, int(dev.get("total_size", 0)) / 1024 ** 3,
               len(parts), a_cnt, len(parts) - a_cnt))

        # 填表
        self.table.setRowCount(0)
        for p in parts:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(p.get("name", "")))
            self.table.setItem(row, 1, QTableWidgetItem(p.get("group_name", "")))
            self.table.setItem(row, 2, QTableWidgetItem(hsize(int(p.get("size", 0)))))
            path = p.get("path") or "（B 槽留空）"
            self.table.setItem(row, 3, QTableWidgetItem(path))

        # 输出路径由工具固定，按当前模式推算显示（与 _build_args 保持一致）
        out = self._expected_out(pkg)
        self.in_out.setText(out)
        self._adopt_existing_super(out)
        notify_success(self, "已解析",
                       "super_def 就绪，共 %d 个逻辑分区。" % len(parts))

    def _adopt_existing_super(self, out=None):
        """若预期输出路径已存在 super.img，则认作可用镜像并点亮刷写按钮。

        覆盖两种情形：本页之前合成过；或用户把别处合成的 super.img 放到了预期位置。
        不存在则清空 _super_img、置灰刷写按钮。
        """
        out = out or self._expected_out()
        if out and os.path.isfile(out):
            self._super_img = out
            size = hsize(os.path.getsize(out))
            self.lbl_status.setText("✓ 检测到已有 super.img（%s）：\n%s" % (size, out))
        else:
            self._super_img = ""
            if not self._busy:
                self.lbl_status.setText("就绪。")
        self._update_flash_btn()

    def _update_flash_btn(self):
        """按「有可用 super.img + 设备可写 + 不在合成中」统一刷新刷写按钮。

        三处（_adopt_existing_super / _set_busy / set_enabled）共用，避免各自维护
        一套判断、出现引用不存在的状态的错误。
        """
        has_img = bool(self._super_img and os.path.isfile(self._super_img))
        can_write = "write" in self._allowed
        self.btn_flash.setEnabled(has_img and can_write and not self._busy)

    # ---------------- 合成
    def _expected_out(self, pkg=None):
        """推算 super.img 输出路径（工具 v1.0.1 不支持 --output，位置固定）。

        domestic 模式 → <固件包>/IMAGES/super.img
        fullota 模式  → <FULL_OTA>/super.img
        """
        if self.rb_full.isChecked():
            ota = self.in_ota.text().strip()
            return os.path.join(os.path.abspath(ota), "super.img") if ota else ""
        pkg = pkg or self.in_pkg.text().strip()
        return os.path.join(pkg, "IMAGES", "super.img")

    def _build_args(self):
        """构造 oplus_super_packer 命令行参数，并推算输出 super.img 路径。
        """
        # 子进程在独立临时目录里跑（工具会在 cwd 建/删 .temp），所以 --path
        # 等必须传绝对路径，否则相对路径会相对临时目录解析。
        pkg = os.path.abspath(self.in_pkg.text().strip())
        args = ["--path", pkg]
        out = self._expected_out(pkg)
        if self.rb_full.isChecked():
            ota_text = self.in_ota.text().strip()
            if not ota_text:
                notify_warning(self, "提示", "fullota 模式需填写有效的 FULL_OTA 目录。")
                return None
            ota = os.path.abspath(ota_text)
            if not os.path.isdir(ota):
                notify_warning(self, "提示", "fullota 模式需填写有效的 FULL_OTA 目录。")
                return None
            args += ["--fullota", ota]
        if not self.chk_vab.isChecked():
            args.append("--no-vab")
        args += ["--mslots", self.cmb_mslots.currentText()]
        if self.chk_sparse.isChecked():
            args.append("--sparse")
        if self.chk_abab.isChecked():
            args.append("--abab")
        pre = self.in_preload.text().strip()
        if pre:
            args += ["--preload", os.path.abspath(pre)]
        com = self.in_company.text().strip()
        if com:
            args += ["--company", os.path.abspath(com)]
        return args, out

    def _start_pack(self):
        self._closing = False
        if self._worker is not None:
            notify_warning(self, "提示", "已有合成任务在运行。")
            return
        if not os.path.isfile(SUPER_PACKER_PY):
            notify_error(self, "缺少工具",
                         "未找到 oplus_super_packer：\n%s\n"
                         "请确认该目录与 MTKFlasher 同级。" % SUPER_PACKER_PY)
            return
        pkg = self.in_pkg.text().strip()
        if not pkg or not os.path.isdir(pkg):
            notify_warning(self, "提示", "请先选择有效的固件包目录。")
            return
        nv, defpath = self._find_super_def(pkg)
        if not defpath:
            notify_warning(self, "提示", "固件包里没有 super_def.json，无法合成。")
            return
        built = self._build_args()
        if not built:
            return
        args, out = built
        self._super_img = out

        # 二次确认：合成耗时长、占磁盘
        if not confirm(self, "开始合成 super.img",
                       "固件包：%s\n输出：%s\n\n"
                       "合成需展开多个 GB 级 sparse 镜像，耗时较长且占用临时磁盘空间。\n"
                       "确定开始？" % (pkg, out)):
            return

        if not self.main.begin_local_task("正在合成 super.img…"):
            notify_warning(self, "提示", "主窗口有任务在运行，请等待完成后再合成。")
            return
        self._local_task = True
        self.main.append_log("[super] %s %s\n"
                             % (config.PYTHON_EXE, " ".join(_q(a) for a in args)))
        self._set_busy(True)
        self.lbl_status.setText("正在合成…")
        try:
            # 不在固件包目录里建 .temp（只读包会失败，也会污染用户目录）；
            # 用 data/ 下的临时目录，结束后连同 .temp 一起删。
            config.ensure_dirs()
            self._pack_cwd = tempfile.mkdtemp(prefix="mtksuper_",
                                              dir=config.WORK)
            self._worker = SuperPackerWorker(args, cwd=self._pack_cwd)
            self._worker.line.connect(self._on_line)
            self._worker.progress.connect(self._on_progress)
            self._worker.done.connect(self._on_done)
            self._worker.start()
        except Exception as exc:
            self._cleanup_pack_cwd()
            self._worker = None
            self._set_busy(False)
            self._end_local_task("合成启动失败")
            notify_error(self, "合成启动失败", str(exc))

    def _on_line(self, text):
        self.main.append_log(text if text.endswith("\n") else text + "\n")

    def _on_progress(self, pct, text):
        if pct < 0:
            self.main.set_progress_indeterminate(text or "正在写入 super.img…")
            self.lbl_status.setText((text or "正在合成…") + "…")
            return
        if self.main.progress.maximum() == 0:
            self.main.set_progress_determinate()
        pct = max(0, min(100, int(pct)))
        self.main.on_progress(pct)
        if text:
            self.main.lbl_op.setText(text)
            self.lbl_status.setText("%s（%d%%）" % (text, pct))

    def _end_local_task(self, label):
        if self._local_task:
            self._local_task = False
            self.main.set_progress_determinate()
            self.main.end_local_task(label)

    def _on_done(self, rc, _out, timed_out):
        self._cleanup_pack_cwd()
        self._set_busy(False)
        self._worker = None
        self.main.set_progress_determinate()
        if self._closing:
            self.main.on_progress(0)
            self._end_local_task("已中止")
            return
        if rc == 0:
            self.main.on_progress(100)
            self._end_local_task("super.img 合成完成")
            self.lbl_status.setText("✓ super.img 合成完成：%s" % self._super_img)
            notify_success(self, "合成完成", "super.img 已生成：%s" % self._super_img)
            # 刷写按钮由 _set_busy(False)→_update_flash_btn() 统一决定：
            # 文件已生成 + 设备可写 才点亮（这里不再单独 setEnabled(True)）。
            if not os.path.isfile(self._super_img):
                self.lbl_status.setText(
                    "合成流程结束，但未在预期位置找到 super.img：%s" % self._super_img)
        else:
            self.main.on_progress(0)
            self._end_local_task("合成超时" if timed_out else "合成失败")
            self.lbl_status.setText(
                "合成失败（%s）。详见运行日志。" % ("超时" if timed_out else "退出码 %d" % rc))
            notify_error(self, "合成失败", "退出码 %d，详见运行日志。" % rc)

    def _cleanup_pack_cwd(self):
        """删除合成用的临时工作目录（工具在里面建 .temp）。"""
        cwd = self._pack_cwd
        self._pack_cwd = None
        if cwd:
            shutil.rmtree(cwd, ignore_errors=True)

    def _abort(self):
        if self._worker is not None:
            self._worker.stop()
            self.lbl_status.setText("正在中止…")

    def is_busy(self):
        """是否有本地合成任务在跑（供主窗口关闭前判断）。"""
        return self._worker is not None

    def shutdown(self):
        """退出前停止合成线程，返回 True 表示线程已结束。"""
        self._closing = True
        w = self._worker
        if w is None:
            self._end_local_task("已中止")
            return True
        w.stop()
        if not w.wait(5000):
            try:
                w._kill_tree()
            except Exception:
                pass
            if not w.wait(3000):
                return False
        self._worker = None
        self._cleanup_pack_cwd()
        self._set_busy(False)
        self.main.set_progress_determinate()
        self.main.on_progress(0)
        self._end_local_task("已中止")
        return True

    def _set_busy(self, busy):
        self._busy = busy
        self.btn_pack.setEnabled(not busy)
        self.btn_abort.setEnabled(busy)
        self._update_flash_btn()

    def set_enabled(self, allowed):
        """连接状态变化时由主窗口统一调用。

        合成 super 是纯本地操作，不依赖设备连接——始终可点。仅「刷写 super」需要
        设备在线（write 权限）且已有可用 super.img，故只 gate 刷写按钮。
        """
        self._allowed = allowed
        self._update_flash_btn()

    # ---------------- 刷写
    def _flash_super(self):
        img = self._super_img
        if not img or not os.path.isfile(img):
            notify_warning(self, "提示", "请先合成 super.img。")
            return
        if not self.main.device_meta.get("sector_size"):
            notify_warning(self, "提示", "请先连接设备并读取分区表。")
            return
        # 两道硬拦（此前完全没有，是全应用最危险的一处写入）：
        #   sparse —— 写进去的是稀疏元数据而不是真实数据，分区内容直接坏掉；
        #   容量   —— 引擎按 super 分区扇区数写、length=min(fsize,length)，
        #             镜像超出部分被静默截断，super 里的逻辑分区全部错位。
        if is_sparse(img):
            notify_error(self, "镜像是 sparse 格式，已拒绝刷写",
                         "super.img 是 Android sparse 格式（%s）。\n"
                         "直接写入会把稀疏元数据当成真实数据，分区内容会坏掉。\n"
                         "请先展开成 raw 再刷写。" % os.path.basename(img))
            return
        # super 是关键大分区，刷错=开不了机，强制二次确认。
        # 容量校验必须在确认之前、且不能跳过：cap==0 说明分区表里没有 super
        # （没读到表 / 表损坏 / 该机型无动态分区），此时既无法校验镜像是否超容量，
        # 按名 w 也必然 "Couldn't detect partition"。宁可拒绝并要求重读分区表，
        # 也不要让"引擎静默截断 + 用户以为刷成功"的组合出现。
        cap = int((self.main.tab_part.meta.get("super") or {}).get("size") or 0)
        size = os.path.getsize(img)
        if not cap:
            notify_error(self, "未读到 super 分区容量，已拒绝刷写",
                         "当前分区表里没有 super 分区（或分区表尚未读取）。\n"
                         "无法校验镜像是否超出分区容量，超出部分会被引擎静默截断，"
                         "super 内的逻辑分区会全部错位。\n\n"
                         "请先在「分区表」页重新读取分区表，确认设备确有 super 分区"
                         "（大小 %s）后再刷写。" % hsize(size))
            return
        if size > cap:
            notify_error(self, "镜像超过 super 分区容量，已拒绝刷写",
                         "镜像 %s 为 %s，超过设备 super 分区容量 %s。\n"
                         "超出部分会被静默截断，super 内的逻辑分区会全部错位。\n"
                         "请确认 super_def.json 与固件包匹配，或缩小分区布局。"
                         % (os.path.basename(img), hsize(size), hsize(cap)))
            return
        if not confirm(self, "危险：刷写 super 分区",
                       "将把以下镜像写入设备 super 分区（%s）：\n%s\n\n"
                       "super 含全部动态分区（system/vendor/odm/my_* 等），刷错或写入不匹配"
                       "的镜像会导致设备无法启动，且不可撤销。\n\n确定继续？"
                       % (hsize(os.path.getsize(img)), img)):
            return
        self.main.run_command(["w", "super", img], kind="write",
                              label="刷写 super")


def _q(s):
    """给日志里带空格的参数加引号（仅展示用）。"""
    s = str(s)
    return '"%s"' % s if (" " in s) else s
