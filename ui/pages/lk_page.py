# -*- coding: utf-8 -*-
"""LK 修补页：对 lk.img 做 AArch64 指令级修补（纯本地，不碰设备）。

注意：本页只产出镜像文件，不写设备。刷入走「分区表」页的写入 lk（那里已有危险
确认）。刷之前必须先清数据，见页首警告。
"""
import contextlib
import io
import os

from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from ..fluent import (
    PushButton, PrimaryPushButton, LineEdit, CheckBox, TableWidget,
    confirm, notify_warning, notify_error, notify_success,
    Card, BodyLabel, HintCard, PlainTextEdit, FlowLayout,
)

from .. import theme
from ..util import hsize
import lk_patch as lk

# 结果码 → 表格显示文字（PR_FAIL 及任何未知值都显示"失败"）。
# PR_OK 分两种说法：分析（dry-run）没写文件，不能说"已修补"。
_STATUS = {lk.PR_OK: "已修补", lk.PR_ALREADY: "已存在", lk.PR_SKIP: "跳过"}
_STATUS_DRY = {**_STATUS, lk.PR_OK: "可修补"}


class LkPatchWorker(QThread):
    """后台跑修补。10MB 镜像约 0.7 秒，仍放线程里，避免按钮按下后界面停住。"""

    done = Signal(int, str, list, str)   # (rc, 日志文本, 命中明细, 已写出的路径)

    def __init__(self, path, cats, write, out_path=None, parent=None):
        super().__init__(parent)
        self.path = path
        self.cats = cats
        self.write = write
        self.out_path = out_path

    def run(self):
        buf = io.StringIO()
        stats = []
        try:
            with contextlib.redirect_stdout(buf):
                rc, _ok, _already, _skip, _fail = lk.process_file(
                    self.path, self.cats, write=self.write,
                    stats_out=stats, out_path=self.out_path)
        except Exception as e:
            self.done.emit(-1, buf.getvalue() + "\n运行出错：%s\n" % e, stats, "")
            return
        written = self.out_path if (self.write and rc == 0) else ""
        self.done.emit(rc, buf.getvalue(), stats, written)


class LkPage(QWidget):
    """LK 修补页：分析 → 确认 → 修补并保存。"""

    # 补丁默认会关掉 bl2_ext 校验，确认项文案要前后一致（_sync_ack_gate 也会用）。
    _ACK_BL2 = ("我知道修补会关闭 bl2_ext 安全校验（免授权深刷）："
                "EL3 校验策略恒返回 0，之后加载的镜像不再校验，"
                "等于移除设备的一道信任保护。")

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._worker = None
        self._busy = False
        self._img = ""
        self._detect = None      # {"lk": (off, len) | None, "bl2": (off, len) | None}
        self._build()

    # ---------------- UI
    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)

        v.addWidget(HintCard(
            "按 AArch64 指令语义自动定位修补点，不依赖固件版本。纯本地、不碰设备，"
            "只产出 <镜像>_patched.img，刷入需另行操作。",
            level="info"))

        v.addWidget(HintCard(
            "刷入修补后的 LK 前必须先清除数据。\n"
            "修补会改变 BL 锁定状态，TEE 无法解密旧数据——不清数据直接刷，"
            "设备会卡在解密/启动失败。请先在「分区表」页擦除 userdata（或恢复出厂），"
            "再刷 lk。\n\n"
            "修补后 LK 不保证正确：仅在 OPPO / 一加系列实测通过，其他品牌理论上可用"
            "但未经验证。刷入前请确保有可回滚的原机 lk 备份。",
            level="warning"))

        # ---- 镜像
        gin = Card("镜像")
        g = gin.body
        r = QHBoxLayout()
        self.in_img = LineEdit()
        self.in_img.setReadOnly(True)
        self.in_img.setPlaceholderText("选择 lk.img（原始镜像，或含 lk 分区的整包）")
        b_pick = PushButton("选择镜像…")
        b_pick.clicked.connect(self._pick_image)
        r.addWidget(self.in_img, 1)
        r.addWidget(b_pick)
        g.addLayout(r)
        self.lbl_detect = BodyLabel("尚未选择镜像")
        g.addWidget(self.lbl_detect)
        v.addWidget(gin)

        # ---- 修补项
        gcat = Card("修补项")
        g = gcat.body
        bar = FlowLayout()
        self.chk_lock = CheckBox("伪装回锁（强制显示已锁定）")
        self.chk_orange = CheckBox("去黄字警告（Orange 状态）")
        self.chk_wp = CheckBox("去写保护（UFS 写保护门控）")
        for c in (self.chk_lock, self.chk_orange, self.chk_wp):
            c.setChecked(True)
            bar.addWidget(c)
        g.addLayout(bar)
        # 这条必须显式写出来：它不受勾选控制，用户只勾"去黄字"也会一并生效。
        g.addWidget(BodyLabel(
            "bl2_ext 安全校验（免授权深刷）不在此处控制：镜像里只要有 bl2_ext 分区"
            "就会自动一并修补——它把 EL3 的校验策略改成恒返回 0，之后的镜像不再校验。"))
        v.addWidget(gcat)

        # ---- 风险确认：修补前必须逐条勾选，"修补并保存"才可用
        gack = Card("风险确认")
        g = gack.body
        self.chk_ack_understand = CheckBox(
            "我知道我在做什么，也明白这意味什么：刷入后设备可能变砖、丢数据，"
            "对外显示的 BL 锁定状态会改变。")
        self.chk_ack_unlocked = CheckBox(
            "我知道当前手机处于解锁状态：引导加载程序解锁时（seccfg），"
            "Preloader 会跳过对 bl2_ext 分区的校验。（设备适用于 fenrir 漏洞）")
        self.chk_ack_bl2 = CheckBox(self._ACK_BL2)
        for c in (self.chk_ack_understand, self.chk_ack_unlocked, self.chk_ack_bl2):
            c.setChecked(False)
            g.addWidget(c)
        g.addWidget(BodyLabel(
            "刷入修补后的 LK 前必须先清除数据（擦除 userdata 或恢复出厂），"
            "否则 TEE 无法解密旧数据，设备会卡在解密/启动失败。"))
        v.addWidget(gack)

        # 复选框 / 镜像 / 输出目录任一变化都重算"修补并保存"是否可点：
        # 换镜像可能改变 bl2_ext 项是否适用，先选输出目录时输入框还是空的。
        # （in_out 在下面的"输出"卡里创建，连接统一放在构建末尾。）
        self.chk_ack_understand.stateChanged.connect(self._sync_ack_gate)
        self.chk_ack_unlocked.stateChanged.connect(self._sync_ack_gate)
        self.chk_ack_bl2.stateChanged.connect(self._sync_ack_gate)
        self.in_img.textChanged.connect(self._sync_ack_gate)

        # ---- 输出
        gout = Card("输出")
        g = gout.body
        r3 = QHBoxLayout()
        self.in_out = LineEdit()
        self.in_out.setPlaceholderText("留空 = 与输入同目录，文件名加 _patched")
        b_out = PushButton("浏览…")
        b_out.clicked.connect(self._pick_out)
        r3.addWidget(self.in_out, 1)
        r3.addWidget(b_out)
        g.addLayout(r3)
        v.addWidget(gout)

        # ---- 动作
        act = QHBoxLayout()
        act.setSpacing(8)
        self.btn_analyze = PushButton("分析（不写文件）")
        self.btn_analyze.clicked.connect(lambda: self._run(write=False))
        self.btn_patch = PrimaryPushButton("修补并保存")
        self.btn_patch.clicked.connect(self._patch)
        act.addWidget(self.btn_analyze)
        act.addWidget(self.btn_patch)
        act.addStretch(1)
        self.lbl_status = BodyLabel("就绪")
        act.addWidget(self.lbl_status)
        v.addLayout(act)

        # ---- 结果表
        self.table = TableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["状态", "修补项", "地址", "说明"])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hh = self.table.horizontalHeader()
        # 状态列按内容自适应：固定宽度会被 fluent 表格的内边距吃掉，
        # "已修补" 被截成 "已…"。
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setMinimumHeight(200)
        v.addWidget(self.table, 1)

        # ---- 日志
        self.log = PlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        self.log.setFont(QFont(theme.FONT_MONO, 10))
        self.log.setMinimumHeight(140)
        v.addWidget(self.log)

        self.in_out.textChanged.connect(self._sync_ack_gate)
        self._set_busy(False)

    # ---------------- 输入
    def _pick_image(self):
        _ok, path, _f = theme.file_dialog(
            self, "选择 lk 镜像", self._img, mode="open",
            name_filter="镜像 (*.img *.bin);;All (*)")
        if not path:
            return
        self._img = path
        self.in_img.setText(path)
        if not self.in_out.text().strip():
            self.in_out.setText(os.path.dirname(path))
        # 换镜像后重新确认风险：不同镜像可能含 bl2_ext，不能沿用上一份的勾选。
        self._reset_acknowledgements()
        self._detect_file()

    def _pick_out(self):
        cur = self.in_out.text().strip() or os.path.dirname(self._img)
        _ok, d = theme.file_dialog(self, "选择输出目录", cur, mode="dir")
        if d:
            self.in_out.setText(d)

    def _detect_file(self):
        """识别 MTK 容器（find_partition 需要整份数据；lk.img 在 10MB 量级）。"""
        self._detect = None
        try:
            with open(self._img, "rb") as f:
                img = bytearray(f.read())
        except OSError as e:
            self.lbl_detect.setText("无法读取：%s" % e)
            self._sync_ack_gate()
            return
        try:
            lk_part = lk.find_partition(img, "lk")
            bl2_part = lk.find_partition(img, "bl2_ext")
        except Exception as e:
            self.lbl_detect.setText("识别失败：%s" % e)
            self._sync_ack_gate()
            return
        self._detect = {"lk": lk_part, "bl2": bl2_part}
        bits = ["MTK 容器" if lk_part else "裸镜像"]
        if lk_part:
            bits.append("lk @ 0x%x（%s）" % (lk_part[0], hsize(lk_part[1])))
        if bl2_part:
            bits.append("bl2_ext @ 0x%x（%s）" % (bl2_part[0], hsize(bl2_part[1])))
        else:
            bits.append("不含 bl2_ext（免授权深刷会跳过）")
        self.lbl_detect.setText(" · ".join(bits))
        self._sync_ack_gate()

    # ---------------- 风险确认
    def _ack_checkboxes(self):
        return (self.chk_ack_understand, self.chk_ack_unlocked, self.chk_ack_bl2)

    def _bl2_applicable(self):
        """当前镜像是否会执行 bl2_ext 修补。未选镜像时按"会"要求，不放松门控。"""
        detect = self._detect
        return bool(detect is None or detect.get("bl2"))

    def _all_acknowledged(self):
        for c in self._ack_checkboxes():
            if c is self.chk_ack_bl2 and not self._bl2_applicable():
                continue
            if not c.isChecked():
                return False
        return True

    def _sync_ack_gate(self):
        """三条风险确认没勾齐，或正在修补/分析时，"修补并保存"不可点。"""
        if getattr(self, "btn_patch", None) is None:
            return
        self.btn_patch.setEnabled(not self._busy and self._all_acknowledged())
        if self._bl2_applicable():
            self.chk_ack_bl2.setEnabled(not self._busy)
            self.chk_ack_bl2.setText(self._ACK_BL2)
        else:
            self.chk_ack_bl2.setEnabled(False)
            self.chk_ack_bl2.setText(
                "当前镜像不含 bl2_ext：本次不会执行免授权深刷修补，这一项无需确认。")

    def _missing_acknowledgements(self):
        labels = {
            "understand": "我知道我在做什么",
            "unlocked": "我知道当前手机处于解锁状态",
            "bl2": "我知道会关闭 bl2_ext 安全校验",
        }
        missing = []
        for key, c in zip(("understand", "unlocked", "bl2"),
                          self._ack_checkboxes()):
            if key == "bl2" and not self._bl2_applicable():
                continue
            if not c.isChecked():
                missing.append(labels[key])
        return missing

    def _reset_acknowledgements(self):
        """一次修补完成或换了镜像后重新确认，避免下一次误点直接放行。"""
        for c in self._ack_checkboxes():
            c.blockSignals(True)
            c.setChecked(False)
            c.blockSignals(False)
        self._sync_ack_gate()

    def _cats(self):
        """勾选 → 类别位。注意位 4（值 3）在原脚本里没有含义，不要映射过去。"""
        c = 0
        if self.chk_lock.isChecked():
            c |= 1
        if self.chk_orange.isChecked():
            c |= 2
        if self.chk_wp.isChecked():
            c |= 8
        return c

    def _out_path(self):
        d = self.in_out.text().strip() or os.path.dirname(self._img)
        return os.path.join(d, lk.make_out_name(os.path.basename(self._img)))

    # ---------------- 动作
    def _patch(self):
        if self._worker is not None:
            return
        if not self._img or not os.path.isfile(self._img):
            notify_warning(self, "提示", "请先选择 lk 镜像。")
            return
        if self._cats() == 0:
            notify_warning(self, "提示", "至少要勾选一项修补类别。")
            return
        # 门控：三条风险确认没勾齐就不能进入确认框（按钮此时也应是禁用的）。
        missing = self._missing_acknowledgements()
        if missing:
            notify_warning(
                self, "需要逐条确认风险",
                "请先在上方「风险确认」里勾选以下项：\n\n%s\n\n"
                "其中包含当前手机的锁定状态（seccfg）：设备处于解锁状态时，"
                "Preloader 会跳过对 bl2_ext 分区的校验。"
                % "\n".join("    □ " + m for m in missing))
            return
        out = self._out_path()
        msg = ("将修补 %s\n输出：%s\n\n" % (os.path.basename(self._img), out))
        if self._bl2_applicable():
            msg += ("镜像含 bl2_ext，安全校验（免授权深刷）会自动一并修补——"
                    "EL3 校验策略恒返回 0，之后加载的镜像不再校验。\n\n")
        msg += ("刷入修补后的 LK 前必须先清除数据：BL 状态改变后 TEE 无法解密旧数据，"
                "不清数据会卡在解密/启动失败。\n"
                "修补后 LK 不保证正确（仅在 OPPO / 一加实测），请确保有原机备份。\n\n"
                "确定生成修补镜像吗？")
        if not confirm(self, "确认修补 LK", msg):
            return
        self._run(write=True)

    def _run(self, write):
        if self._worker is not None:
            return
        if not self._img or not os.path.isfile(self._img):
            notify_warning(self, "提示", "请先选择 lk 镜像。")
            return
        cats = self._cats()
        if cats == 0:
            notify_warning(self, "提示", "至少要勾选一项修补类别。")
            return
        out = self._out_path() if write else None
        if write and os.path.abspath(out) == os.path.abspath(self._img):
            notify_error(self, "输出与输入相同",
                         "不能覆盖输入镜像。请换一个输出目录。")
            return
        self.log.clear()
        self.table.setRowCount(0)
        self.lbl_status.setText("正在修补…" if write else "分析中…")
        w = LkPatchWorker(self._img, cats, write, out, parent=self)
        # 结果分支要区分"分析"与"修补并保存"：同样 rc=1，分析模式是没命中特征，
        # 写入模式是写盘失败，混在一起会把失败报成"分析完成"。
        w.done.connect(lambda rc, log, stats, written: self._on_done(
            rc, log, stats, written, write))
        w.finished.connect(self._on_finished)
        self._worker = w
        self._set_busy(True)
        w.start()

    def _on_finished(self):
        self._worker = None
        self._set_busy(False)

    def _on_done(self, rc, log, stats, written, write=False):
        self._append(log)
        self._fill(stats, write=write)
        ok = sum(1 for s in stats if s[3] == lk.PR_OK)
        already = sum(1 for s in stats if s[3] == lk.PR_ALREADY)
        # 只要这次真的尝试过落盘（write=True），无论成败都作废风险确认。
        # 用户已经为这一次写入确认过风险；失败时（写盘失败、运行出错）保留勾选，
        # 换个输出目录再点一次就能直接过确认框，等于把三条确认变成一次性开关。
        # 分析（write=False）不写文件，不消费确认。
        if write:
            self._reset_acknowledgements()
        if written:
            self.lbl_status.setText("已生成：%s" % os.path.basename(written))
            notify_success(self, "修补完成",
                           "已生成 %s（%d 处修补）。\n\n刷入前请先清除数据。"
                           % (os.path.basename(written), ok))
        elif rc < 0:
            self.lbl_status.setText("运行出错")
        elif write and ok:
            # 有命中却没产出文件：读或写失败。process_file 对这两种都返回 rc=1，
            # 而 ok>0，若按分析模式处理就会报成"分析完成：N 处可修补"。
            try:
                out = self._out_path()
            except OSError:
                out = self.in_out.text().strip()
            self.lbl_status.setText("写盘失败，未生成镜像")
            reason = self._last_error(log)
            notify_error(self, "未能写出镜像",
                         "命中 %d 处修补，但没有生成镜像。\n%s\n"
                         "日志里有失败原因，可换一个可写的输出目录后重试。"
                         % (ok, reason or "引擎未给出错误行。"))
            self.main.append_log(
                "[LK] 写盘失败：%s（%d 处命中，%s）\n"
                % (out, ok, reason or "无错误行"))
        elif ok:
            self.lbl_status.setText("分析完成：%d 处可修补" % ok)
        elif already:
            self.lbl_status.setText("镜像已修补过，无需重复修补")
        else:
            self.lbl_status.setText("未找到可修补的特征")
            notify_warning(self, "未命中",
                           "没有找到可修补的特征，可能是不支持的镜像。")

    @staticmethod
    def _last_error(log):
        """取引擎报告里的最后一条错误行，作为失败提示的细节。"""
        for line in reversed((log or "").splitlines()):
            if "错误" in line or "失败" in line:
                return line.strip()
        return ""

    # ---------------- 展示
    def _fill(self, stats, write=True):
        """填命中表。write=False（分析）时状态列说"可修补"，因为文件没写。"""
        self.table.setRowCount(0)
        status = _STATUS if write else _STATUS_DRY
        self.table.setHorizontalHeaderItem(
            0, QTableWidgetItem("状态" if write else "状态（分析）"))
        for name, desc, at, result in stats:
            row = self.table.rowCount()
            self.table.insertRow(row)
            cells = [status.get(result, "失败"), name,
                     ("0x%x" % at) if at else "-", desc]
            for col, val in enumerate(cells):
                self.table.setItem(row, col, QTableWidgetItem(val))

    def _append(self, text):
        if not text:
            return
        self.log.insertPlainText(text)
        self.log.verticalScrollBar().setValue(
            self.log.verticalScrollBar().maximum())

    # ---------------- 生命周期
    def is_busy(self):
        return self._worker is not None

    def shutdown(self):
        """退出前等修补线程收尾；超时返回 False 让主窗口取消关闭。"""
        w = self._worker
        if w is None:
            return True
        if not w.wait(8000):
            return False
        self._worker = None
        return True

    def _set_busy(self, busy):
        self._busy = busy
        self.btn_analyze.setEnabled(not busy)
        self._sync_ack_gate()

    def set_enabled(self, allowed):
        """修补是纯本地操作，不依赖设备连接——始终可点。"""
        pass
