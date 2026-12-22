# -*- coding: utf-8 -*-
"""分区表页：高信息密度 QTableWidget，支持搜索过滤、全选、勾选。

数据来自 Session 解析 mtk.py printgpt 的 GPT 输出。
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView,
    QTableWidgetItem, QVBoxLayout, QWidget, QDialog,
)
from ..fluent import (
    PushButton, PrimaryPushButton, ComboBox, LineEdit, CheckBox, TableWidget,
    confirm, notify_warning, notify_error, notify_success, FlowLayout, BodyLabel,
    ToolTipFilter, ToolTipPosition,
)
import os

from .. import config, theme
from ..util import hsize
from .. import backup as bk
from .. import rawaddr
from ..sparse import is_sparse
from .raw_dialog import RawAddressDialog


# 危险分区的确认级别由 ui.backup.danger_reason 统一给出（引导链 / 基带 /
# 一机一码 / 槽位结构），本页不再维护自己的名单——此前这里只有引导链一份，
# 导致单独写 nvram / persist / seccfg 只弹普通确认。


class PartitionPage(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self.meta = {}
        self._filter_text = ""   # 当前搜索词（小写）；重建表格后重新应用，避免过滤丢失
        self._active_slot = ""   # 当前激活槽 "_a"/"_b"，空 = 未检测或非 A/B 机型
        self._build()

    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(8)

        # 工具条（FlowLayout：容器变窄时自动换行，避免挤压截断）
        bar = FlowLayout()
        bar.setHorizontalSpacing(8)
        bar.setVerticalSpacing(6)
        self.search = LineEdit()
        self.search.setPlaceholderText("搜索分区名…")
        self.search.textChanged.connect(self._filter)
        self.search.setMaximumWidth(240)
        bar.addWidget(self.search)

        self.chk_all = CheckBox("全选")
        self.chk_all.stateChanged.connect(self._toggle_all)
        bar.addWidget(self.chk_all)

        self.lbl_count = LineEdit("共 0 个分区")
        self.lbl_count.setReadOnly(True)
        self.lbl_count.setMaximumWidth(160)
        bar.addWidget(self.lbl_count)

        # 读取输出目录：用户可选，留空 = 默认 data/read
        bar.addWidget(BodyLabel("输出目录"))
        self.in_outdir = LineEdit()
        self.in_outdir.setPlaceholderText("默认 data/read")
        self.in_outdir.setMaximumWidth(220)
        bar.addWidget(self.in_outdir)
        self.btn_browse_out = PushButton("浏览…")
        self.btn_browse_out.clicked.connect(self._browse_outdir)
        bar.addWidget(self.btn_browse_out)

        # 快捷操作：直接对勾选的分区执行（放在"重新读取"左侧）
        self.btn_read_sel = PrimaryPushButton("读取所选")
        self.btn_read_sel.clicked.connect(self._read_selected)
        bar.addWidget(self.btn_read_sel)

        self.btn_write_sel = PushButton("写入所选…")
        self.btn_write_sel.clicked.connect(self._write_selected)
        bar.addWidget(self.btn_write_sel)

        # 擦除深度：快速 = FORMAT 命令（DA 清映射/元数据，秒级，不清数据位）；
        # 完整 = es 逐扇区写零（慢，但覆写全部数据，适合"擦干净再出手/回收"）。
        # 两者都映射到 mtkclient 原生命令，不改引擎。默认快速（快、对闪存寿命友好）。
        bar.addWidget(BodyLabel("擦除"))
        self.cmb_erase = ComboBox()
        self.cmb_erase.addItem("快速", userData="quick")
        self.cmb_erase.addItem("完整（写零）", userData="full")
        self.cmb_erase.setMaximumWidth(120)
        bar.addWidget(self.cmb_erase)

        self.btn_erase_sel = PushButton("擦除所选")
        self.btn_erase_sel.setObjectName("danger")
        self.btn_erase_sel.clicked.connect(self._erase_selected)
        bar.addWidget(self.btn_erase_sel)

        # 恢复出厂：擦 userdata + cache（+可选 metadata）。等价官方恢复出厂的数据层，
        # 但不碰系统/基带。与"擦除所选"分开——语义更明确、避免用户去勾 userdata 误操作。
        self.btn_factory = PushButton("恢复出厂设置…")
        self.btn_factory.setObjectName("danger")
        self.btn_factory.clicked.connect(self._factory_reset)
        bar.addWidget(self.btn_factory)

        self.btn_reload = PushButton("重新读取分区表")
        self.btn_reload.clicked.connect(self._reload)
        bar.addWidget(self.btn_reload)

        # 自定义绝对地址读写（绕过 GPT，GPT 损坏时按物理偏移救数据/调试用）
        self.btn_raw = PushButton("自定义地址读写…")
        self.btn_raw.clicked.connect(self._raw_address)
        bar.addWidget(self.btn_raw)

        # —— 激活槽检测 + preloader 自动选槽写入 ——
        # preloader 物理上在独立 boot 区（boot1=A 槽 / boot2=B 槽），不在 GPT user 区，
        # 按 preloader_a/b 名字写会查不到。刷 preloader 必须写「当前激活槽」对应的
        # boot 区，写错槽 = 设备照样开不了机。这里读 misc（回退 para）自动判定激活槽，
        # 免去人工猜槽位——这是救砖最容易翻车的一步。
        self.lbl_slot = BodyLabel("激活槽：未检测")
        bar.addWidget(self.lbl_slot)

        self.btn_detect_slot = PushButton("检测当前槽")
        self.btn_detect_slot.clicked.connect(self._detect_slot)
        bar.addWidget(self.btn_detect_slot)

        # —— 切槽：改 misc 偏移 0x800 的槽位标志（读 misc → 改字节 → 写回）——
        # 与上面的「检测当前槽」共用同一套 misc@0x800 约定；写错槽会开不了机，
        # 故各带二次确认。A 槽写 "_a"、B 槽写 "_b"。
        self.btn_slot_a = PushButton("设为 A 槽")
        self.btn_slot_a.setObjectName("danger")
        self.btn_slot_a.clicked.connect(lambda: self._switch_slot("_a"))
        bar.addWidget(self.btn_slot_a)

        self.btn_slot_b = PushButton("设为 B 槽")
        self.btn_slot_b.setObjectName("danger")
        self.btn_slot_b.clicked.connect(lambda: self._switch_slot("_b"))
        bar.addWidget(self.btn_slot_b)

        # 未检测到激活槽时的"跳过检测"入口：手动指定要写哪个引导区。
        # 检测到激活槽时默认按槽写；手动选择会覆盖检测结果（不一致时额外确认）。
        bar.addWidget(BodyLabel("引导区"))
        self.cmb_boot = ComboBox()
        self.cmb_boot.addItem("自动（按激活槽）", userData="")
        self.cmb_boot.addItem("boot1（A 槽）", userData="boot1")
        self.cmb_boot.addItem("boot2（B 槽）", userData="boot2")
        self.cmb_boot.setMaximumWidth(150)
        self.cmb_boot.setToolTip(
            "未检测到激活槽时可在这里手动指定引导区，跳过检测直接写入。\n"
            "boot1 = A 槽，boot2 = B 槽；写错槽会导致设备无法启动。")
        self.cmb_boot.installEventFilter(
            ToolTipFilter(self.cmb_boot, showDelay=300,
                          position=ToolTipPosition.TOP))
        bar.addWidget(self.cmb_boot)

        self.btn_write_pre = PushButton("写入 preloader 到激活槽…")
        self.btn_write_pre.clicked.connect(self._write_preloader_active)
        bar.addWidget(self.btn_write_pre)

        v.addLayout(bar)

        # 表格
        self.table = TableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["", "分区名", "偏移", "大小", "类型"])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)  # 分区名自适应长名
        hh.setSectionResizeMode(2, QHeaderView.Interactive)
        hh.setSectionResizeMode(3, QHeaderView.Interactive)
        hh.setSectionResizeMode(4, QHeaderView.Stretch)
        # 勾选框列：Windows 的复选框指示器 + 内边距比 Linux 宽，30px 会把"对号"裁掉，
        # 放宽到 36px 保证完整显示（三处列表同款，见 backup_page/gpt_page）。
        self.table.setColumnWidth(0, 36)
        self.table.setColumnWidth(2, 160)
        self.table.setColumnWidth(3, 120)
        # 允许横向滚动兜底：窗口再窄也能滚到被遮的列，绝不静默截断
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        v.addWidget(self.table, 1)

    # ---------- 数据填充
    def on_partition(self, ev):
        """worker 流式解析到单个分区时调用（实时）。"""
        name = ev["name"]
        if name in self.meta:
            return
        row = self.table.rowCount()
        self.table.insertRow(row)
        item = QTableWidgetItem()
        item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
        item.setCheckState(Qt.Unchecked)
        self.table.setItem(row, 0, item)
        self.table.setItem(row, 1, QTableWidgetItem(name))
        offset = int(ev.get("offset") or 0)
        size = int(ev.get("size") or 0)
        part_type = ev.get("part_type", "")
        self.table.setItem(row, 2, QTableWidgetItem("0x%x" % offset))
        self.table.setItem(row, 3, QTableWidgetItem(hsize(size)))
        self.table.setItem(row, 4, QTableWidgetItem(part_type))
        # 存成和 session.partition_meta 同形的字典：流式期间用户就能按名写/擦，
        # 那些路径读的是 meta[name]["size"]，存事件本身会拿不到。
        self.meta[name] = {"name": name, "offset": offset, "size": size,
                           "type": part_type}
        self.lbl_count.setText("共 %d 个分区" % self.table.rowCount())
        # 流式新增行后按当前搜索词过滤，避免搜索状态下新行破坏过滤视图
        self._apply_filter()

    def load_session(self, session):
        """任务结束后用 Session 的完整元数据刷新（带类型列）。"""
        self.meta = dict(session.partition_meta)
        self._rebuild()

    def reset(self):
        """换设备/重连时清掉上一台设备的分区表与激活槽。

        meta 在进程内只增不减：不清的话，恢复前的机型/容量/布局校验拿的是上一台
        设备的数据（例如先连 A 机读表、再换 B 机直接恢复），护栏形同虚设；
        激活槽同理，那是 A 机的槽位，写 preloader 会写错槽。
        """
        self.meta = {}
        self.table.setRowCount(0)
        self.lbl_count.setText("共 0 个分区")
        self._active_slot = ""
        self._set_slot_label()

    def _rebuild(self):
        # 每条命令收尾都会 load_session -> _rebuild；按分区名记住勾选并恢复，
        # 否则序列执行中用户的选择会被反复清空。
        keep = set(self.selected())
        self.table.setRowCount(0)
        for name, m in self.meta.items():
            row = self.table.rowCount()
            self.table.insertRow(row)
            item = QTableWidgetItem()
            item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            item.setCheckState(Qt.Checked if name in keep else Qt.Unchecked)
            self.table.setItem(row, 0, item)
            self.table.setItem(row, 1, QTableWidgetItem(name))
            self.table.setItem(row, 2, QTableWidgetItem("0x%x" % m.get("offset", 0)))
            self.table.setItem(row, 3, QTableWidgetItem(hsize(m.get("size", 0))))
            self.table.setItem(row, 4, QTableWidgetItem(m.get("type", "")))
        self.lbl_count.setText("共 %d 个分区" % self.table.rowCount())
        # 重建后重新应用搜索过滤，避免操作/刷新后过滤丢失（恢复成全部分区）
        self._apply_filter()

    # ---------- 交互
    def _filter(self, text):
        """搜索框输入变化：保存搜索词并应用到当前所有行。"""
        self._filter_text = text.strip().lower()
        self._apply_filter()

    def _apply_filter(self):
        """按当前搜索词过滤所有行（重建表格后调用，避免过滤丢失）。"""
        text = self._filter_text
        for row in range(self.table.rowCount()):
            name = self.table.item(row, 1).text().lower()
            self.table.setRowHidden(row, bool(text) and text not in name)

    def _toggle_all(self, state):
        # stateChanged 传的是 int（0=未选 / 2=选中）。PySide6 里 int 2 与
        # Qt.CheckState.Checked 枚举直接 `==` 不相等，导致全选失效。统一用
        # Qt.CheckState(state) 构造枚举再比较，兼容 int 与枚举两种传入。
        cs = Qt.CheckState.Checked if Qt.CheckState(state) == Qt.CheckState.Checked \
            else Qt.CheckState.Unchecked
        on = (cs == Qt.CheckState.Checked)
        for row in range(self.table.rowCount()):
            if self.table.isRowHidden(row):
                continue
            # 全选时跳过 userdata 类分区（userdata/cache/metadata）——动辄数 GB、
            # 属用户数据，误选后批量读取/擦除风险高。需单独手动勾选。
            if on and bk.is_factory_reset(self.table.item(row, 1).text()):
                continue
            self.table.item(row, 0).setCheckState(cs)

    def selected(self):
        """返回勾选的分区名列表。"""
        out = []
        for row in range(self.table.rowCount()):
            if self.table.item(row, 0).checkState() == Qt.Checked:
                out.append(self.table.item(row, 1).text())
        return out

    def _reload(self):
        self.main.toggle_connect()

    # ---------------- 快捷操作：直接对勾选分区执行
    def _sel_or_warn(self):
        sel = self.selected()
        if not sel:
            notify_warning(self, "提示", "请先在表格左侧勾选要操作的分区。")
        return sel

    def _browse_outdir(self):
        """选择读取分区的保存目录（留空 = 默认 data/read）。"""
        cur = self.in_outdir.text().strip() or config.DIR_READ
        config.ensure_dirs()
        _ok, d = theme.file_dialog(self, "选择读取输出目录", cur, mode="dir")
        if d:
            self.in_outdir.setText(d)

    def _read_outdir(self):
        """返回读取输出目录：用户填的优先，否则默认 data/read。

        手输目录不存在时先创建；创建失败返回 ""（调用方中止），否则引擎
        写文件时会报一个与目录无关的错，很难排查。
        """
        config.ensure_dirs()
        d = self.in_outdir.text().strip() or config.DIR_READ
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            notify_error(self, "输出目录不可用",
                         "无法创建目录：\n%s\n\n%s" % (d, e))
            return ""
        return d

    def _read_selected(self):
        sel = self._sel_or_warn()
        if not sel:
            return
        if not self._confirm_factory(sel):
            return
        out = self._read_outdir()
        if not out:
            return
        # 逐分区构建序列（每分区一步），而非一条 r p1,p2 批量命令：
        # 批量命令是单步，进度条只能 0→100%（看不到整体）；改成序列后，
        # 整体进度 = (已完成分区 + 当前分区进度)/总分区数，多分区读取时
        # 进度条随分区一格格推进。持久 server 会话握手一次、命令排队复用，
        # 逐分区不会增加握手开销。
        # 注意：rl 只接受一个 directory（读全部），不接受分区名，不能用在这里。
        # 分区名来自设备 GPT，不能直接拼进路径（名字里可能有 / 或 ..）。
        # 与备份页共用 safe_filename 的清洗规则。
        steps = [
            (["r", name, os.path.join(out, bk.safe_filename(name))], name)
            for name in sel
        ]
        self.main.run_sequence(steps, "读取分区", kind="read")

    def _erase_mode(self):
        """返回选中的擦除深度："quick" 或 "full"。"""
        return self.cmb_erase.currentData() or "quick"

    def _erase_args(self, name, mode):
        """构造单分区擦除命令。

        quick → e（FORMAT：DA 清映射/元数据，秒级，不逐位清数据）。
        full  → es（逐扇区写零，慢但覆写全部数据）。

        es 的写零循环按传入的 sectors 从分区起点顺序写。引擎侧 da_es 已修为按
        分区真实扇区数裁剪（越界即中止），但那是最后一道闸；这里必须先用 GPT
        分区大小 ÷ 设备扇区大小算出**精确**扇区数，且在除不尽时拒绝——除不尽
        说明 device_meta 里的 sector_size 与解析分区表时用的不一致（过期/错存储
        类型），此时算出的扇区数不可信，宁可中止也不冒越界擦掉相邻分区的险。
        返回 None = 缺少必要信息或参数不可信，调用方应中止。
        """
        if mode == "quick":
            return ["e", name]
        sector_size = self.main.device_meta.get("sector_size", 0)
        size = self.meta.get(name, {}).get("size", 0)
        if not sector_size or not size:
            return None
        # 除不尽 = sector_size 可疑（分区大小在 GPT 里恒为扇区整数倍）。此时
        # 不能靠 floor 兜底——若 sector_size 偏小，floor 结果反而偏大、仍会越界。
        if size % sector_size != 0:
            notify_warning(
                self, "扇区参数不一致，已中止完整擦除",
                "分区「%s」大小 %d 字节不是设备扇区 %d 的整数倍，说明扇区参数"
                "可能与解析分区表时不一致。\n为避免越界擦除相邻分区，已中止完整"
                "擦除。请先「重新读取分区表」刷新扇区参数，或改用快速擦除。"
                % (name, size, sector_size))
            return None
        return ["es", name, str(max(1, size // sector_size))]

    def _erase_selected(self):
        sel = self._sel_or_warn()
        if not sel:
            return
        if not self._confirm_factory(sel):
            return
        mode = self._erase_mode()
        depth = ("完整擦除（逐扇区写零，耗时较长）" if mode == "full"
                 else "快速擦除（FORMAT，秒级）")
        crit = [(p, bk.danger_reason(p)) for p in sel if bk.danger_reason(p)]
        if crit:
            if not self._confirm("危险：包含关键分区",
                                 "所选包含关键分区：\n%s\n\n"
                                 "擦除方式：%s\n\n"
                                 "全部 %d 个分区：%s\n\n确定继续吗？"
                                 % ("\n".join("    %s — %s" % (n, r) for n, r in crit[:6]),
                                    depth, len(sel),
                                    ", ".join(sel[:6]) + ("…" if len(sel) > 6 else ""))):
                return
        else:
            if not self._confirm("危险：擦除分区",
                                 "将永久擦除 %d 个分区：%s\n擦除方式：%s\n"
                                 "此操作不可恢复。\n\n确定继续吗？"
                                 % (len(sel),
                                    ", ".join(sel[:6]) + ("…" if len(sel) > 6 else ""),
                                    depth)):
                return
        # 逐分区序列擦除：每分区一步，全部所选都会被擦除，整体进度随分区推进。
        steps = self._build_erase_steps(sel, mode)
        if steps is None:
            return
        label = "完整擦除分区" if mode == "full" else "擦除分区"
        self.main.run_sequence(steps, label, kind="erase")

    def _build_erase_steps(self, names, mode):
        """把分区名列表转成擦除命令序列。完整擦除缺扇区信息时弹提示并返回 None。"""
        steps = []
        for name in names:
            args = self._erase_args(name, mode)
            if args is None:
                notify_warning(self, "提示",
                               "缺少分区大小或设备扇区信息，无法执行完整擦除。\n"
                               "请先「重新读取分区表」拿到设备扇区参数后再试，"
                               "或改用快速擦除。")
                return None
            steps.append((args, name))
        return steps

    def _factory_reset(self):
        """恢复出厂设置：擦 userdata + cache + metadata。

        等价官方恢复出厂的「数据层」，但不碰系统/基带/关键分区，设备仍可启动。
        - metadata（FBE 加密元数据）必须一并格：清掉后下次开机强制重新加密，
          避免残留旧加密态导致无法正常初始化。这是与「格机救砖」场景的区别——
          那种 userdata 已丢、metadata 留着无用；主动恢复出厂则三者都要清。
        - persist 不在此列：MTK 上属基带/RF 一机一码，清了可能无信号，绝不作为
          出厂数据清除。
        """
        present = [n for n in ("userdata", "cache", "metadata")
                   if any(self.table.item(r, 1).text() == n
                          for r in range(self.table.rowCount()))]
        if not present:
            notify_warning(self, "提示", "分区表中没有 userdata/cache/metadata，无法恢复出厂。")
            return
        mode = self._erase_mode()
        depth = ("完整擦除（逐扇区写零， userdata 动辄数 GB，会非常慢）" if mode == "full"
                 else "快速擦除（FORMAT，秒级）")
        if not self._confirm(
                "恢复出厂设置",
                "将擦除以下用户数据分区，效果等同恢复出厂（不碰系统/基带）：\n\n"
                "    %s\n\n"
                "所有用户数据、已装应用、账号将被清除，且不可恢复。\n"
                "metadata 一并清除后，下次开机会重新初始化加密。\n"
                "擦除方式：%s\n\n确定继续吗？"
                % ("\n    ".join(present), depth)):
            return
        steps = self._build_erase_steps(present, mode)
        if steps is None:
            return
        label = "恢复出厂设置（完整擦除）" if mode == "full" else "恢复出厂设置"
        self.main.run_sequence(steps, label, kind="erase")

    def _refuse_sparse(self, img, what):
        """sparse 镜像一律拒绝写入：写进去的是稀疏头/块元数据，不是真实数据。

        super 页与刷写页 preflight 都有这道硬拦，本页的三个写入入口此前漏了——
        用户从 OTA/payload 里取到的 boot.img 常常是 sparse，写下去分区就废了。
        返回 True = 已弹错，调用方必须中止。
        """
        if not is_sparse(img):
            return False
        notify_error(
            self, "镜像是 sparse 格式，已拒绝写入",
            "%s：%s 是 Android sparse 镜像。\n"
            "直接写入会把稀疏元数据当成真实数据，%s 会损坏。\n"
            "请先展开成 raw 再写入（「scatter/payload 刷写」页会自动展开）。"
            % (what, os.path.basename(img), what))
        return True

    def _write_selected(self):
        sel = self._sel_or_warn()
        if not sel:
            return
        if len(sel) != 1:
            notify_warning(self, "提示", "单次写入只支持一个分区，请只勾选一个目标分区。")
            return
        _ok, img, _filt = theme.file_dialog(
            self, "选择镜像文件（%s）" % sel[0], mode="open",
            name_filter="镜像 (*.bin *.img);;All (*)")
        if not img or not os.path.exists(img):
            return
        part = sel[0]
        if self._refuse_sparse(img, "分区「%s」" % part):
            return
        # 单分区写没有走 flash 页的 preflight；这里补同样的硬校验：镜像超过分区
        # 容量时引擎按分区扇区数写、超出部分被静默截断（writeflash 的
        # length=min(fsize,length)），属数据损坏，直接拒绝。
        size = int(self.meta.get(part, {}).get("size") or 0)
        if size:
            img_size = os.path.getsize(img)
            if img_size > size:
                notify_error(
                    self, "镜像大于分区，已拒绝写入",
                    "镜像 %s 为 %d 字节，超过分区「%s」容量（%d 字节）。\n"
                    "引擎会按分区扇区数静默截断，已拒绝写入。"
                    % (os.path.basename(img), img_size, part, size))
                return
        if not self._confirm_factory(sel):
            return
        reason = bk.danger_reason(part)
        if reason:
            if not self._confirm("危险：写入关键分区",
                                 "分区「%s」：%s。\n镜像: %s\n\n确定继续吗？"
                                 % (part, reason, os.path.basename(img))):
                return
        else:
            if not self._confirm("确认写入", "将把镜像写入分区「%s」，该操作不可撤销。\n"
                                            "确定继续吗？" % part):
                return
        self.main.run_command(["w", part, img], kind="write", label="写入 %s" % part)

    def _confirm(self, title, text):
        return confirm(self, title, text, yes="确认执行", cancel="取消")

    def _confirm_factory(self, sel):
        """userdata 类分区（恢复出厂会清、含用户数据）操作前的二次确认。

        读取也确认：userdata 动辄数 GB，误读耗时长且占满磁盘；擦除/写入则是
        不可逆的数据销毁。返回 True=继续，False=用户取消。
        """
        hit = [p for p in sel if bk.is_factory_reset(p)]
        if not hit:
            return True
        return self._confirm(
            "警告：包含用户数据分区",
            "所选包含 userdata 类分区：%s\n"
            "这类分区存用户数据，恢复出厂会清空；读取耗时占空间，擦除/写入不可恢复。\n\n"
            "确定继续吗？" % ", ".join(hit))

    def _raw_address(self):
        """自定义绝对地址读写：弹对话框收集参数，校验后按 ro/wo 执行。

        读取（≤16MB 单命令）直接 run_command(kind=read)；写入先做双重确认——
        绝对地址绕过 GPT 保护，写错位置可能损坏数据甚至变砖。
        """
        md = self.main.device_meta
        # 写 boot 硬件区时的容量上限：boot1/boot2 走裸写、不按区容量截断，
        # 超出会溢出覆盖相邻存储。DA 未探测到容量时退回 4MB（与 preloader
        # 写入路径同一口径）。
        dlg = RawAddressDialog(self, boot_sizes={
            b: bk.preloader_region_size(md, b) or bk.PRELOADER_REGION_SIZE
            for b in ("boot1", "boot2")},
            disk_size=int(md.get("disk_size") or 0))
        if dlg.exec() != QDialog.Accepted:
            return
        plan = dlg.plan()
        write = plan["args"][0] == "wo"
        desc = rawaddr.describe(plan["unit"], plan["start"], plan["size"])
        # 范围过大提示（不阻止）：超过 SOFT_LIMIT(16MB) 时提醒耗时，避免误填超大范围
        # 跑太久。读取/写入都提示；写入的并入下方确认框，读取单独确认一次。
        size_note = ""
        if plan["size"] > rawaddr.SOFT_LIMIT:
            size_note = ("\n范围较大（%s），读取/写入耗时较长，请耐心等待或缩小范围。"
                         % hsize(plan["size"]))
        if write and plan["parttype"]:
            size_note += ("\n已按 %s 引导区容量 %s 校验写入上限。"
                          % (plan["parttype"], hsize(bk.preloader_region_size(
                              md, plan["parttype"]) or bk.PRELOADER_REGION_SIZE)))
        if write:
            if not confirm(
                    self, "确认按绝对地址写入",
                    "将按绝对地址写入：\n%s\n源文件：%s\n%s\n\n"
                    "绝对地址绕过 GPT 分区保护，起始地址或大小填错、写到错误位置"
                    "都可能损坏数据甚至变砖。\n\n确定继续？" % (desc, plan["file"], size_note)):
                return
            kind, label = "write", "裸写 %s @0x%x" % (plan["unit"], plan["start"])
        else:
            if size_note:
                if not confirm(self, "读取范围较大",
                               "读取范围较大：\n%s\n"
                               "耗时较长，请耐心等待或缩小范围。确定继续？" % desc):
                    return
            kind, label = "read", "裸读 %s @0x%x" % (plan["unit"], plan["start"])
        self.main.append_log("[raw] %s → %s\n" % (desc, plan["file"]))
        self.main.run_command(plan["args"], kind=kind, label=label)

    def set_enabled(self, allowed):
        op_ok = ("read" in allowed or "write" in allowed or "erase" in allowed)
        self.btn_reload.setEnabled("gpt" in allowed or "connect" in allowed)
        self.btn_read_sel.setEnabled(op_ok)
        self.btn_write_sel.setEnabled(op_ok)
        self.btn_erase_sel.setEnabled(op_ok)
        self.btn_factory.setEnabled("erase" in allowed)
        # 自定义绝对地址读写：读/写都需要设备在线
        self.btn_raw.setEnabled(op_ok)
        # 槽位检测只要能读设备即可；写入 preloader 还需设备空闲
        self.btn_detect_slot.setEnabled(op_ok)
        self.btn_write_pre.setEnabled(op_ok)
        self.cmb_boot.setEnabled(op_ok)
        # 切槽要读+写 misc，需设备可读写
        self.btn_slot_a.setEnabled(op_ok)
        self.btn_slot_b.setEnabled(op_ok)

    # ---------------- 激活槽检测 + preloader 自动选槽写入
    def _set_slot_label(self):
        if not self._active_slot:
            self.lbl_slot.setText("激活槽：未检测（可在「引导区」手动选）")
        else:
            boot = bk.SLOT2BOOT.get(self._active_slot, "?")
            self.lbl_slot.setText("激活槽：%s → 写 boot%s"
                                  % (self._active_slot, boot[-1]))

    def _detect_slot(self):
        """读 misc（失败回退 para）判定当前激活槽，结果回填到 lbl_slot。"""
        config.ensure_dirs()
        misc_path = os.path.join(config.DIR_READ, "misc.bin")
        para_path = os.path.join(config.DIR_READ, "para.bin")
        # 先清掉旧文件，避免读到上一次的残留误判
        for p in (misc_path, para_path):
            try:
                os.remove(p)
            except OSError:
                pass
        # 两步都标 best_effort：para 只是 misc 的回退源，很多机型根本没有 para
        # 分区。若让失败中止序列，misc 读成功也会被判「检测失败」——救砖的
        # preloader 选槽就彻底不可用了。两条各自的成败由 _slot_detected 判定。
        steps = [
            (["r", "misc", misc_path], "读 misc", True),
            (["r", "para", para_path], "读 para", True),
        ]
        self.main.run_sequence(steps, "检测激活槽", kind="read",
                               done=self._slot_detected)

    def _slot_detected(self, results):
        """序列完成：优先用 misc，回退 para，解析槽位标志。

        读取失败时盘上可能只是半截文件（引擎的读失败只打日志、rc 仍是 0，
        现在由解析器判失败）。半截 misc/para 判出来的槽位是随机的，按它写
        preloader 会写错 boot 区 => 变砖，故失败的那一份一律不用。

        misc 和 para 是两个独立来源：任一读成功且解析出槽位即可判定；只有
        两份都失败才报错，都成功但都没槽位标志才判「非 A/B 机型」。
        """
        config.ensure_dirs()
        by_label = {label: rc for rc, label in results}
        # 只有 rc == 0 的那一份才可信；缺项（序列未执行到）同样视为不可信。
        usable, failed = [], []
        for label, name in (("读 misc", "misc.bin"), ("读 para", "para.bin")):
            rc = by_label.get(label, -1)
            if rc != 0:
                failed.append((rc, label))
                continue
            p = os.path.join(config.DIR_READ, name)
            if os.path.isfile(p) and os.path.getsize(p) > 0x802:
                usable.append((name, p))
        if not usable:
            self._active_slot = ""
            self._set_slot_label()
            first = failed[0] if failed else (-1, "misc/para")
            notify_error(
                self, "槽位检测失败，未识别激活槽",
                "读取 %s 失败（退出码 %s），盘上可能只有半截镜像。\n"
                "半截的 misc/para 不能用来判槽位——按错槽写 preloader 会变砖。\n\n"
                "请重新连接设备后再点「检测当前槽」，或用「引导区」下拉框"
                "手动指定 boot1（A 槽）/ boot2（B 槽）。"
                % (first[1], first[0]))
            return
        slot = ""
        for name, p in usable:
            slot = bk.active_slot_from_misc(p)
            if slot:
                if name == "para.bin":
                    self.main.append_log(
                        "[槽位] misc 不可用，已回退 para 判定激活槽\n")
                break
        self._active_slot = slot
        self._set_slot_label()
        if failed:
            self.main.append_log(
                "[槽位] %s 读取失败（退出码 %s），已忽略；%s\n"
                % (failed[0][1], failed[0][0],
                   ("由另一份镜像判出 %s" % slot) if slot else "未能判出槽位"))
        if slot:
            notify_warning(self, "当前激活槽",
                           "设备当前激活槽：%s（写入 preloader 应写 %s）"
                           % (slot, bk.SLOT2BOOT.get(slot, "?")))
        else:
            notify_warning(self, "未识别到激活槽",
                           "misc/para 里没有读到 A/B 槽标志。\n"
                           "可能是非 A/B 机型，或槽位标志不在预期偏移。\n"
                           "可在「引导区」下拉框手动选择 boot1（A 槽）/ "
                           "boot2（B 槽）后再刷 preloader。")

    def _write_preloader_active(self):
        """把 preloader 镜像刷到激活槽对应的 boot 区。

        默认按「检测当前槽」的结果自动选槽；未检测时允许用「引导区」下拉框
        手动指定（跳过检测）。手动选择与检测结果不一致时额外确认。
        """
        detected = bk.SLOT2BOOT.get(self._active_slot or "") or ""
        manual = self.cmb_boot.currentData() or ""
        boot, source = bk.resolve_preloader_boot(self._active_slot, manual)
        if not boot:
            notify_warning(
                self, "提示",
                "尚未判定激活槽。\n\n"
                "可以先点「检测当前槽」；\n"
                "或在「引导区」下拉框选择 boot1（A 槽）/ boot2（B 槽）跳过检测，"
                "手动指定要写入的引导区。")
            return
        if source == "manual" and detected and manual != detected:
            if not self._confirm(
                    "引导区与激活槽不一致",
                    "检测到的激活槽是 %s（对应 %s），但手动选择了 %s。\n\n"
                    "写错槽会导致设备无法启动。确定按 %s 写入吗？"
                    % (self._active_slot, detected, manual, manual),
                    yes="仍写入 %s" % manual, cancel="取消"):
                return
        slot_note = ("手动选择" if source == "manual"
                     else "激活槽 %s" % self._active_slot)
        _ok, img, _f = theme.file_dialog(
            self, "选择 preloader 镜像", mode="open",
            name_filter="镜像 (*.bin *.img);;All (*)")
        if not img or not os.path.exists(img):
            return
        if self._refuse_sparse(img, "引导区 %s" % boot):
            return
        # 引导区容量硬校验：--parttype boot1/boot2 走裸写（从偏移 0 顺序写、不
        # clamp 到引导区实际容量），镜像超过引导区大小会溢出覆盖相邻存储 => 硬砖。
        # 优先用 DA 上报的实际容量；未探测到时退回 4MB 并明确告警。
        img_size = os.path.getsize(img)
        region_size = bk.preloader_region_size(self.main.device_meta, boot)
        if not region_size:
            region_size = bk.PRELOADER_REGION_SIZE
            notify_warning(
                self, "引导区容量未知",
                "未从 DA 获取到 %s 的实际容量，暂按 4MB 校验。\n"
                "若本机 boot 区小于 4MB，写入仍有溢出风险，请确认镜像大小。" % boot)
        if img_size > region_size:
            notify_error(self, "镜像超过引导区容量，已拒绝写入",
                         "所选镜像 %s 为 %d 字节，超过引导区 %s 的容量（%d 字节）。\n"
                         "裸写会溢出覆盖相邻存储导致硬砖，请确认镜像是本机 "
                         "preloader（正常约 1–2MB）。"
                         % (os.path.basename(img), img_size, boot,
                            region_size))
            return
        if not self._confirm(
                "危险：写入 preloader（%s）" % boot,
                "将把 preloader 镜像写入%s对应的引导区 %s。\n\n"
                "镜像：%s（%d 字节）\n\n"
                "preloader 是 BootROM 加载的第一级，刷错或写错槽会导致设备无法启动。\n"
                "确定继续吗？" % (slot_note, boot, os.path.basename(img),
                                img_size)):
            return
        # parttype=boot1/boot2 时 mtkclient 走裸写路径（从偏移 0 顺序写），
        # 不查 GPT，故分区名占位用 "preloader" 即可，起作用的是 --parttype。
        self.main.run_command(
            ["w", "preloader", img, "--parttype", boot],
            kind="write", label="写入 preloader → %s（%s）" % (boot, slot_note))

    # ---------------- 切槽：改 misc@0x800 槽位标志
    def _switch_slot(self, slot):
        """切到指定槽（"_a"/"_b"）：读 misc → 改 0x800 两字节 → 写回。

        与「检测当前槽」共用 misc@0x800 约定。写错槽设备照样开不了机，故强确认。
        分两步（读、写各一条命令），中间在本地改字节，复用 main.run_command 的 cb。
        """
        if self.main.busy:
            notify_warning(self, "提示", "已有任务在运行，请稍候。")
            return
        if not self._confirm(
                "危险：切换激活槽到 %s" % slot.strip("_").upper(),
                "将把 misc 分区偏移 0x800 的槽位标志改为「%s」。\n\n"
                "切换激活槽会改变下次启动的 system/boot 等分区，写错槽或目标槽"
                "系统损坏会导致设备无法启动。\n确定继续吗？" % slot):
            return
        config.ensure_dirs()
        path = os.path.join(config.DIR_READ, "misc_switch.bin")
        try:
            os.remove(path)
        except OSError:
            pass
        self._slot_target = slot
        # 第一步：读 misc 镜像；完成回调里改字节并发起写回
        if not self.main.run_command(
                ["r", "misc", path], kind="read", label="读取 misc（切槽）",
                cb=lambda rc, to: self._slot_switch_write(path, rc)):
            notify_error(self, "切槽失败",
                         "命令未提交：无法建立设备会话，请重新连接后重试。")

    def _slot_switch_write(self, path, rc):
        """读 misc 完成后：改 0x800 两字节为目标槽，再发起写回。"""
        if rc != 0:
            notify_error(self, "切槽失败", "读取 misc 失败（退出码 %s）。" % rc)
            return
        try:
            with open(path, "rb") as f:
                data = bytearray(f.read())
            if len(data) < 0x802:
                raise ValueError("misc 长度不足（<0x802），定位不到槽位标志。")
            data[0x800:0x802] = self._slot_target.encode("ascii")
            with open(path, "wb") as f:
                f.write(data)
        except Exception as e:
            notify_error(self, "切槽失败", str(e))
            return
        if not self.main.run_command(
                ["w", "misc", path], kind="write",
                label="写入槽位 %s" % self._slot_target,
                cb=lambda rc2, to: self._slot_switch_done(rc2)):
            notify_error(self, "切槽失败",
                         "写入命令未提交：无法建立设备会话，misc 未被修改。")

    def _slot_switch_done(self, rc):
        """写回完成：刷新槽位标签并提示结果。"""
        if rc == 0:
            self._active_slot = self._slot_target
            self._set_slot_label()
            notify_success(self, "切槽完成",
                           "已切换到 %s 槽。重启设备后生效。" % self._slot_target)
        else:
            notify_error(self, "切槽失败", "写入 misc 失败（退出码 %s）。" % rc)
