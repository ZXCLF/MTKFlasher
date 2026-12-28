# -*- coding: utf-8 -*-
"""页面层的 Qt 冒烟测试（offscreen）。

只覆盖"纯状态 + 表格"这类不弹窗、不碰设备的逻辑：勾选在刷新后保持、
GPT 页容量输入的空值/回填。真实刷写流程仍靠真机回归。
"""
import os

import pytest
from PySide6.QtCore import Qt

pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def win(app):
    from ui.main import MainWindow
    return MainWindow()


class _Sess:
    partition_meta = {
        "boot_a": {"offset": 0x1000, "size": 0x100000, "type": "EFI"},
        "userdata": {"offset": 0x200000, "size": 0x1000000, "type": "EFI"},
    }


def test_partition_selection_survives_rebuild(win):
    page = win.tab_part
    page.load_session(_Sess())
    page.table.item(0, 0).setCheckState(Qt.Checked)      # boot_a
    page.table.item(1, 0).setCheckState(Qt.Unchecked)    # userdata
    page.load_session(_Sess())                           # 命令收尾刷新
    assert page.table.item(0, 0).checkState() == Qt.Checked
    assert page.table.item(1, 0).checkState() == Qt.Unchecked


def test_backup_selection_survives_refresh(win):
    page = win.tab_backup
    win.device_meta["sector_size"] = 512
    page.refresh()
    names = [r["name"] for r in page._rows]
    page.table.item(names.index("userdata"), 0).setCheckState(Qt.Checked)
    page.table.item(names.index("boot_a"), 0).setCheckState(Qt.Unchecked)
    page.refresh()
    names = [r["name"] for r in page._rows]
    assert page.table.item(names.index("userdata"), 0).checkState() == Qt.Checked
    assert page.table.item(names.index("boot_a"), 0).checkState() == Qt.Unchecked


class _SessFull:
    """覆盖三个分类的分区表：nvram 同属基带与一机一码，nvcfg 仅属基带。"""
    partition_meta = {
        "nvram": {"offset": 0x0, "size": 0x1000, "type": "EFI"},
        "nvcfg": {"offset": 0x1000, "size": 0x1000, "type": "EFI"},
        "boot_a": {"offset": 0x2000, "size": 0x100000, "type": "EFI"},
        "userdata": {"offset": 0x300000, "size": 0x2000000, "type": "EFI"},
    }


def _fresh_backup_page(win):
    """清空备份页的分区表并加载覆盖三个分类的会话。"""
    page = win.tab_backup
    win.tab_part.load_session(_SessFull())
    win.device_meta["sector_size"] = 512
    page.table.setRowCount(0)
    page._rows = []
    return page


def test_backup_category_boxes_follow_the_recommended_default(win):
    """首次填充列表时，三个分类快选复选框必须与默认推荐集一致（勾选）。"""
    page = _fresh_backup_page(win)
    page.refresh()

    assert page._cat_boxes["baseband"].isChecked()
    assert page._cat_boxes["bootchain"].isChecked()
    assert page._cat_boxes["onecode"].isChecked()
    names = [r["name"] for r in page._rows]
    assert page.table.item(names.index("nvram"), 0).checkState() == Qt.Checked
    assert page.table.item(names.index("boot_a"), 0).checkState() == Qt.Checked
    assert page.table.item(names.index("userdata"), 0).checkState() == Qt.Unchecked

    win.tab_part.load_session(_Sess())


def test_backup_category_box_state_survives_refresh_and_bulk_actions(win):
    """取消某分类只取消仅属于该分类的分区；刷新保留选择，批量按钮同步复选框。"""
    page = _fresh_backup_page(win)
    page.refresh()
    names = [r["name"] for r in page._rows]

    page._cat_boxes["baseband"].setChecked(False)
    assert page.table.item(names.index("nvcfg"), 0).checkState() == Qt.Unchecked
    assert page.table.item(names.index("nvram"), 0).checkState() == Qt.Checked

    page.refresh()                                   # 刷新保留用户的选择
    assert not page._cat_boxes["baseband"].isChecked()

    page._select_critical()                          # 推荐集按钮重新勾上三个分类
    assert page._cat_boxes["baseband"].isChecked()
    assert page._cat_boxes["bootchain"].isChecked()
    assert page._cat_boxes["onecode"].isChecked()

    page._set_all_checked(False)
    assert not any(box.isChecked() for box in page._cat_boxes.values())
    page._set_all_checked(True)
    assert all(box.isChecked() for box in page._cat_boxes.values())

    win.tab_part.load_session(_Sess())


def test_gpt_disk_capacity_requires_input(win):
    page = win.tab_gpt
    page.in_disk.setText("")
    assert page._disk_bytes() is None
    page.on_disk_detected(549755813888)
    assert page.in_disk.text() == "549755813888"
    assert page._disk_bytes() == 549755813888


# ---------------- 恢复前的容量校验 ----------------
# 引擎按设备 GPT 的分区扇区数写、length=min(fsize,length)，镜像超出分区的
# 部分会被静默截断。刷写页有这道硬拦，恢复路径此前没有。

def _manifest_one(name, path, size):
    from ui import backup
    return backup.Manifest(items=[backup.BackupItem(
        name=name, file=os.path.basename(path), size=size, sha256="x",
        size_bytes=size)])


def test_restore_rejects_image_larger_than_partition(win, tmp_path, monkeypatch):
    d = tmp_path / "bak"
    d.mkdir()
    (d / "nvram.bin").write_bytes(b"\x00" * 8192)
    monkeypatch.setattr(win.tab_part, "meta", {"nvram": {"size": 4096}})
    errs, _w = win.tab_backup._verify_restore_sizes(
        _manifest_one("nvram", d / "nvram.bin", 8192), str(d))
    assert errs and "超过设备分区容量" in errs[0]


def test_restore_rejects_manifest_size_mismatch(win, tmp_path, monkeypatch):
    d = tmp_path / "bak"
    d.mkdir()
    (d / "nvram.bin").write_bytes(b"\x00" * 100)
    monkeypatch.setattr(win.tab_part, "meta", {"nvram": {"size": 4096}})
    errs, _w = win.tab_backup._verify_restore_sizes(
        _manifest_one("nvram", d / "nvram.bin", 8192), str(d))
    assert errs and "与清单记录" in errs[0]


def test_restore_warns_when_partition_absent_from_device(win, tmp_path, monkeypatch):
    # GPT 损坏 / 重建后再恢复：设备表里没有该分区是合法场景，只告警不阻断
    d = tmp_path / "bak"
    d.mkdir()
    (d / "mystery.bin").write_bytes(b"\x00" * 100)
    monkeypatch.setattr(win.tab_part, "meta", {})
    errs, warns = win.tab_backup._verify_restore_sizes(
        _manifest_one("mystery", d / "mystery.bin", 100), str(d))
    assert errs == []
    assert warns and "跳过容量校验" in warns[0]


# ---------------- 恢复前的布局一致性确认 ----------------
# start_lba 不参与写入（按分区名 w），不一致只是证据：说明 GPT 被改过或备份
# 来自另一台设备。既不静默通过，也不硬拒，要用户明确知情。

def test_restore_asks_when_partition_offsets_differ(win, tmp_path, monkeypatch):
    from ui import backup
    page = win.tab_backup
    monkeypatch.setattr(page, "_restore_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(page, "_manifest", backup.Manifest(
        sector_size=512, total_sectors=0x80000,
        items=[backup.BackupItem(name="boot_a", file="boot_a.bin",
                                 start_lba=2048, size_bytes=0)]), raising=False)
    win.device_meta.clear()
    win.device_meta.update(sector_size=512, total_sectors=0x80000)
    monkeypatch.setattr(win.tab_part, "meta", {"boot_a": {"offset": 8192 * 512}})
    asked = []
    monkeypatch.setattr(page, "_confirm_restore", lambda m, names: True)
    import ui.pages.backup_page as bp
    monkeypatch.setattr(bp, "confirm",
                        lambda *a, **k: asked.append(a) or False)
    page._restore_gpt_read(1)          # rc!=0：跳过读当前 GPT
    assert asked, "start_lba 不一致时必须让用户确认"
    assert "布局" in str(asked[0][1])
    assert "已取消" in page.lbl_restore.text()


def test_window_title_shows_version(win):
    """标题栏要带版本号：用户反馈问题时能直接读出跑的哪个版本。"""
    from ui import config
    assert config.APP_VERSION in win.windowTitle()


# ---------------- 备份收尾：短读必须让整次备份失败 ----------------
# 引擎读失败只打日志、rc 仍是 0，writedata 已把半截文件留在盘上。若照常生成
# manifest，记的是残缺文件的真实大小和 SHA256——校验永远自洽，恢复时必然放行。

def test_backup_manifest_rejects_short_read(win, tmp_path):
    from ui import backup
    (tmp_path / "nvram.bin").write_bytes(b"\x00" * 0x100)
    sel = [{"name": "nvram", "start_lba": 0, "size": 0x1000}]
    with pytest.raises(backup.BackupError) as ei:
        win.tab_backup._write_manifest(str(tmp_path), sel)
    msg = str(ei.value)
    assert "读取不完整" in msg and "nvram" in msg


def test_backup_manifest_rejects_missing_file(win, tmp_path):
    from ui import backup
    sel = [{"name": "boot_a", "start_lba": 0, "size": 0x1000}]
    with pytest.raises(backup.BackupError) as ei:
        win.tab_backup._write_manifest(str(tmp_path), sel)
    assert "boot_a" in str(ei.value)


def test_backup_manifest_rejects_empty_file_when_size_unknown(win, tmp_path):
    """分区容量未知（size 为 0）时，0 字节文件同样要拦下。

    "got < want" 在 want == 0 时恒为假，空文件会溜进 manifest；它 SHA256 自洽、
    生成时校验通过，直到真要恢复才被 verify_backup 拒掉——把问题推迟到最坏的
    时刻。verify_backup 对 0 字节是一律拒绝的，备份侧必须同口径。
    """
    from ui import backup
    (tmp_path / "nvram.bin").write_bytes(b"")
    sel = [{"name": "nvram", "start_lba": 0, "size": 0}]     # 容量未知
    with pytest.raises(backup.BackupError) as ei:
        win.tab_backup._write_manifest(str(tmp_path), sel)
    assert "nvram" in str(ei.value) and "空" in str(ei.value)


# ---------------- 刷写页：设备容量按 payload 的 A/B 名解析 ----------------
# payload 用无后缀名（boot），设备 GPT 上是 boot_a/boot_b；容量校验必须按
# 解析后的设备名取，否则取不到容量 = 不做校验。

def test_flash_device_sizes_resolve_payload_ab_names(win, monkeypatch):
    from ui import flash_plan as fp
    page = win.tab_flash
    page._items = fp.payload_items([
        {"partition_name": "boot", "size_in_bytes": 0x1000}])
    page._name_map = {"boot": "boot_a"}
    monkeypatch.setattr(win.tab_part, "meta", {"boot_a": {"size": 0x2000}})

    assert page._device_sizes() == {"boot": 0x2000}


# ---------------- 换设备 / 换命令：陈旧状态必须清掉（M1/M2 回归）----------------

class _FakeSignal:
    def connect(self, *a, **k):
        pass

    def disconnect(self, *a, **k):
        pass


class _FakeServerSession:
    """替代 MtkServerSession：只提供 _ensure_srv_session 用到的接口。"""

    def __init__(self, base_args, kind="connect", parent=None):
        self.base_args = list(base_args)
        self.session = type("Parser", (), {
            "partition_meta": {}, "sector_size": 0, "total_sectors": 0,
            "disk_size": 0, "device": {}, "failed": False})()
        self.proc = None
        self._stop = False
        for name in ("line", "progress", "device", "partition", "storage",
                     "boot_sizes", "done"):
            setattr(self, name, _FakeSignal())

    def start(self):
        pass

    def isRunning(self):
        return False

    def deleteLater(self):
        pass


def test_new_session_clears_stale_device_state(win, monkeypatch):
    """换设备重连后，旧机的扇区/容量/机型/分区表必须清掉。

    否则不重新读表就恢复，match_target 拿上一台设备的数据比对，机型/容量校验
    全部"通过"——README 承诺的护栏形同虚设。
    """
    import ui.main as main_mod
    win.device_meta.update(sector_size=512, total_sectors=0x1000,
                           model="OLD-MODEL", platform="OLD-CHIP")
    win.tab_part.load_session(_Sess())
    win.tab_part._active_slot = "_a"
    win._srv_session = None
    monkeypatch.setattr(main_mod, "MtkServerSession", _FakeServerSession)

    try:
        assert win._ensure_srv_session() is True
        assert win.device_meta == {}
        assert win.tab_part.meta == {}
        assert win.tab_part._active_slot == ""
    finally:
        win._srv_session = None
        win._active_parser = None


def test_partition_reset_clears_table_and_slot(win):
    page = win.tab_part
    page.load_session(_Sess())
    page._active_slot = "_a"
    page._set_slot_label()
    assert page.table.rowCount() > 0

    page.reset()

    assert page.meta == {}
    assert page.table.rowCount() == 0
    assert page._active_slot == ""


def test_flash_device_names_come_from_the_partition_page(win, monkeypatch):
    """设备分区名从分区表页的 meta 取：解析器的表按命令重建，写/擦后就空了。"""
    page = win.tab_flash
    monkeypatch.setattr(win.tab_part, "meta", {"boot_a": {"size": 0x1000}})
    assert page._device_gpt_names() == {"boot_a"}

    monkeypatch.setattr(win.tab_part, "meta", {})
    assert page._device_gpt_names() is None


# ---------------- 端口监听：不能把 MediaTek 口打回第一个口 ----------------

def test_port_monitor_keeps_the_mediatek_port_selected(win, monkeypatch):
    """口号变化后重填下拉时，必须保住 refresh_ports 选中的 MediaTek 口。

    旧实现重填后无条件 setCurrentIndex(0)，把刚选中的 MediaTek 口打回第一个口；
    而口号漂移的时刻正是最容易连错串口的时刻。
    """
    page = win
    ports = [("COM1", "USB Serial Port"),
             ("COM7", "MediaTek PreLoader USB VCOM")]
    monkeypatch.setattr(page, "_ports_now", lambda: ports)
    monkeypatch.setattr(page, "busy", False)
    page.cmb_mode.setCurrentIndex(1)      # COM 模式（触发一次 refresh_ports）
    page._last_port_names = None

    try:
        page._port_monitor_tick()
        assert page.cmb_port.currentData() == "COM7"
    finally:
        page.cmb_mode.setCurrentIndex(0)


# ---------------- 恢复早退：状态行不能停在"正在校验" ----------------

def test_restore_abort_updates_the_status_text(win, tmp_path, monkeypatch):
    import ui.pages.backup_page as backup_page
    d = tmp_path / "bak"
    d.mkdir()
    (d / "boot_a.bin").write_bytes(b"\x00" * 16)
    from ui import backup
    m = backup.Manifest(items=[backup.BackupItem(
        "boot_a", "boot_a.bin", 16,
        sha256=backup.sha256_file(str(d / "boot_a.bin")), size_bytes=16)])
    backup.save_manifest(m, str(d))

    page = win.tab_backup
    win.device_meta.clear()               # 未连接设备 -> 校验到一半早退
    # mode="dir" 的 file_dialog 返回 (exec, 路径) 两个值
    monkeypatch.setattr(backup_page.theme, "file_dialog",
                        lambda *a, **k: (True, str(d)))

    page._restore()

    assert "中止" in page.lbl_restore.text()


# ---------------- 备份/恢复的 SHA256 哈希：进度 + 取消 ----------------
# GB 级备份的哈希要几十秒到几分钟。以前把整个窗口 setEnabled(False)，用户既看不到
# 进展也点不到取消；现在只禁用本页控件，进度走全局进度条，取消走线程安全的标志。

def test_hash_progress_updates_the_bar(win):
    page = win.tab_backup
    page._on_hash_progress(50, 200)
    assert "25%" in page.lbl_status.text()
    assert win.progress.value() == 25


def test_hash_progress_cb_throttles_by_percent(win):
    page = win.tab_backup
    got = []
    page.hash_progress.connect(lambda d, t: got.append((d, t)))

    cb = page._make_progress_cb()
    cb(1, 1000)      # 0%
    cb(5, 1000)      # 0%，与上一次同百分比 -> 不重复 emit
    cb(15, 1000)     # 1%
    cb(999, 1000)    # 99%

    assert got == [(1, 1000), (15, 1000), (999, 1000)]


# ---------------- 哈希校验期间不能并发发起设备命令 ----------------
# _run_hash 曾只禁用本页控件；main.busy 仍是 False、状态仍是 IDLE，
# STATE_RULES[IDLE] 含 write，于是备份页之外的"刷写/擦除"全都可点，
# run_command 放行 -> SHA256 线程与 DA 写入同时跑。

def test_hash_holds_the_busy_lock_so_other_pages_cannot_start(win):
    page = win.tab_backup
    seen = {}

    def fn():
        # 在哈希线程内记录主窗口状态：此时应当"忙"
        seen["busy"] = win.busy
        seen["state"] = win.sm.state
        return 1

    page._run_hash(fn)

    assert seen["busy"] is True, "哈希期间必须占住 busy"
    from ui.state import AppState
    assert seen["state"] is AppState.WORKING
    # 收尾必须完全复位，否则备份页会永久停在"操作中"
    assert win.busy is False
    assert win.sm.state is AppState.IDLE


def test_run_command_is_refused_while_the_hash_runs(win):
    """哈希期间发起设备命令必须被拒（而不是与校验线程并发）。"""
    page = win.tab_backup
    refused = {}

    def fn():
        refused["ret"] = win.run_command(["printgpt"], kind="connect",
                                         label="读取分区表")

    page._run_hash(fn)

    assert refused["ret"] is False


def test_run_sequence_is_refused_while_the_hash_runs(win):
    page = win.tab_backup
    refused = {}

    def fn():
        win.run_sequence([(["x"], "s1")], "序列", done=lambda r: None)
        refused["seq"] = win._seq

    page._run_hash(fn)

    assert refused["seq"] is None, "哈希期间序列不该启动"


def test_hash_is_refused_when_a_device_command_is_running(win):
    """反向：设备命令在跑时不能启动哈希（两个方向共用一把锁）。"""
    page = win.tab_backup
    called = []
    win.busy = True
    try:
        outcome = page._run_hash(lambda: called.append(1))
    finally:
        win.busy = False

    assert called == [], "已有设备任务时不该启动哈希线程"
    assert outcome["ok"] is False
    assert "已有任务在运行" in outcome["error"]


def test_abort_during_hash_cancels_it_without_unlocking(win, monkeypatch):
    """哈希期间点"停止"：置取消标志并等它自己收尾，不能先解锁 busy。

    先解锁会让"中止"之后界面立刻允许发起设备命令，而校验线程还在跑。
    """
    import time
    from PySide6.QtCore import QTimer
    import ui.main as main_mod

    page = win.tab_backup
    monkeypatch.setattr(main_mod, "confirm", lambda *a, **k: True)
    observed = {}

    def fn():
        while True:
            if page._cancel.is_set():
                observed["busy_at_cancel"] = win.busy
                from ui import backup
                raise backup.Cancelled("已取消")
            time.sleep(0.01)

    QTimer.singleShot(50, win.abort)
    page._run_hash(fn)

    assert observed.get("busy_at_cancel") is True, "取消时 busy 不能被提前复位"
    assert win.busy is False, "收尾后必须解锁"
    assert page.lbl_status.text() == "已取消"


def test_hash_can_be_cancelled_from_the_ui(win):
    """点"取消校验"后哈希线程要尽快退出（按块检查取消标志）。"""
    import time

    from PySide6.QtCore import QTimer

    from ui import backup

    page = win.tab_backup

    def fn():
        while True:
            if page._cancel.is_set():
                raise backup.Cancelled("已取消")
            time.sleep(0.01)

    QTimer.singleShot(50, page._cancel_hash)     # 在嵌套事件循环里触发
    outcome = page._run_hash(fn)

    assert outcome["ok"] is False
    assert page.is_busy() is False
    assert page.lbl_status.text() == "已取消"
    assert not page.btn_cancel.isEnabled()


def test_backup_shutdown_sets_the_cancel_flag(win):
    page = win.tab_backup
    page._cancel.clear()
    assert page.is_busy() is False
    assert page.shutdown() is True
    assert page._cancel.is_set()


def test_close_is_blocked_while_the_backup_hash_runs(win, monkeypatch):
    """哈希期间关窗必须先确认：否则窗口销毁、QThread 仍在跑 -> PySide abort。"""
    import ui.main as main_mod
    from PySide6.QtGui import QCloseEvent

    class _Worker:                    # 只满足 is_busy() / shutdown() 的接口
        def wait(self, ms=0):
            return True

    asked = []
    win.tab_backup._hash_worker = _Worker()
    monkeypatch.setattr(main_mod, "confirm",
                        lambda *a, **k: asked.append(a) or False)
    ev = QCloseEvent()
    try:
        win.closeEvent(ev)
    finally:
        win.tab_backup._hash_worker = None

    assert asked, "哈希在跑时必须弹确认"
    assert not ev.isAccepted()


def test_close_is_cancelled_when_the_engine_thread_will_not_stop(win, monkeypatch):
    """引擎线程杀不掉时必须取消关闭，不能照常 accept。

    closeEvent 停 server 的最后一步是 wait(3000)；旧代码不看返回值就 accept，
    窗口销毁时 QThread 仍在运行 -> PySide 直接 abort（无提示的进程崩溃）。
    """
    import ui.main as main_mod
    from PySide6.QtGui import QCloseEvent

    class _StuckServer:
        def isRunning(self):
            return True

        def stop(self):
            pass

        def _kill_tree(self):
            pass

        def wait(self, ms=0):
            return False          # 永远停不下来

    monkeypatch.setattr(main_mod, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(win, "_srv_session", _StuckServer(), raising=False)
    ev = QCloseEvent()
    try:
        win.closeEvent(ev)
    finally:
        win._srv_session = None

    assert not ev.isAccepted(), "线程仍在跑时销毁窗口会 abort"
    assert any("已取消关闭" in t for t in win.log.toPlainText().splitlines())


def test_write_manifest_smoke_with_progress(win, tmp_path, monkeypatch):
    """_write_manifest 的调用签名与 _backup_done 的 lambda 一致（端到端冒烟）。

    重构过签名：漏一个 kwargs 只会在真机备份收尾时才炸，这里用一份最小
    合法 GPT 把它锁住。
    """
    import mtk_gpt
    from ui import backup

    sector, total = 512, 2048
    pgpt, _sgpt = mtk_gpt.generate_gpt_images(
        [mtk_gpt.ResolvedPartition("boot_a", 40, 100, 0)],
        total * sector, sector)

    out = tmp_path / "Backup"
    (out / "gpt").mkdir(parents=True)
    (out / "gpt" / "primary.bin").write_bytes(pgpt)
    (out / "boot_a.bin").write_bytes(b"x" * 16)

    monkeypatch.setitem(win.device_meta, "sector_size", sector)
    monkeypatch.setitem(win.device_meta, "total_sectors", total)
    monkeypatch.setitem(win.device_meta, "disk_size", total * sector)
    sel = [{"name": "boot_a", "start_lba": 40, "size": 16}]
    seen = []
    try:
        win.tab_backup._write_manifest(
            str(out), sel,
            progress_cb=lambda d, t: seen.append((d, t)),
            cancel=lambda: False)
    finally:
        win.device_meta.clear()

    m = backup.load_manifest(str(out))
    assert [i.name for i in m.items] == ["boot_a"]
    assert seen[-1] == (16, 16)
