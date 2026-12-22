# -*- coding: utf-8 -*-
"""LK 修补页的离线回归（offscreen）。

覆盖不弹窗、不碰设备的纯状态逻辑：勾选 → 类别位、输出路径推导、容器识别
文案、命中表的状态映射、结果状态机的全部分支，以及"缺输入/缺勾选/用户取消"
时不启动后台任务。最后一条用真实返回形状驱动后台线程，验证"命中但写盘失败"
不会被报成"分析完成"，分析模式的状态列也不会说成"已修补"。

真实修补由 tests/test_lk_patch.py 覆盖，这里只管页面的接线。
"""
import os
import struct

import pytest

pytest.importorskip("PySide6")

import lk_patch as lk


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def win(app):
    from ui.main import MainWindow
    return MainWindow()


def _container(entries, total):
    """按 MTK 分区头布局合成镜像，供识别用例使用。"""
    img = bytearray(total)
    for name, off, size in entries:
        struct.pack_into("<I", img, off, lk.MTK_MAGIC)
        struct.pack_into("<I", img, off + 4, size)
        struct.pack_into("<I", img, off + 0x34, 0x200)
        raw = name.encode("utf-8")
        img[off + 8:off + 8 + len(raw)] = raw
    return img


def test_categories_map_to_script_bits(win):
    page = win.tab_lk
    page.chk_lock.setChecked(True)
    page.chk_orange.setChecked(False)
    page.chk_wp.setChecked(False)
    assert page._cats() == 1

    page.chk_orange.setChecked(True)
    assert page._cats() == 3

    page.chk_wp.setChecked(True)
    # 第三项是位 8 而不是 4：脚本只认 1 / 2 / 8，4 没有含义
    assert page._cats() == 11

    for c in (page.chk_lock, page.chk_orange, page.chk_wp):
        c.setChecked(False)
    assert page._cats() == 0


def test_out_path_defaults_to_input_dir(win, tmp_path):
    page = win.tab_lk
    page._img = str(tmp_path / "lk.img")
    page.in_out.setText("")
    assert page._out_path() == str(tmp_path / "lk_patched.img")

    page.in_out.setText(str(tmp_path / "out"))
    assert page._out_path() == str(tmp_path / "out" / "lk_patched.img")


def test_detect_reports_container_offsets(win, tmp_path):
    p = tmp_path / "lk.img"
    p.write_bytes(_container([("lk", 0x0, 0xE00), ("bl2_ext", 0x1000, 0xC00)], 0x2000))
    page = win.tab_lk
    page._img = str(p)
    page._detect_file()
    text = page.lbl_detect.text()
    assert "MTK 容器" in text
    assert "lk @ 0x200" in text
    assert "bl2_ext @ 0x1200" in text


def test_detect_without_bl2_says_it_will_skip(win, tmp_path):
    p = tmp_path / "lk.img"
    p.write_bytes(_container([("lk", 0x0, 0xE00)], 0x2000))
    page = win.tab_lk
    page._img = str(p)
    page._detect_file()
    assert "不含 bl2_ext" in page.lbl_detect.text()


def test_fill_maps_status_and_address(win):
    page = win.tab_lk
    page._fill([
        ("全局状态读取", "desc", 0x61B64, lk.PR_OK),
        ("锁定状态检查", "desc", 0x12744, lk.PR_ALREADY),
        ("bl2 安全校验", "desc", 0, lk.PR_SKIP),
        ("某修补项", "desc", 0, lk.PR_FAIL),
    ])
    assert page.table.rowCount() == 4
    assert [page.table.item(r, 0).text() for r in range(4)] == \
        ["已修补", "已存在", "跳过", "失败"]
    assert page.table.item(0, 2).text() == "0x61b64"
    assert page.table.item(2, 2).text() == "-"      # 地址 0 显示占位符


def test_fill_in_analysis_mode_does_not_claim_patched(win):
    # 分析不写文件：PR_OK 只能说"可修补"，表头也要点明是分析结果
    page = win.tab_lk
    page._fill([("全局状态读取", "desc", 0x61B64, lk.PR_OK),
                ("锁定状态检查", "desc", 0x12744, lk.PR_ALREADY),
                ("某修补项", "desc", 0, lk.PR_FAIL)], write=False)
    assert [page.table.item(r, 0).text() for r in range(3)] == \
        ["可修补", "已存在", "失败"]
    assert page.table.horizontalHeaderItem(0).text() == "状态（分析）"

    page._fill([("全局状态读取", "desc", 0x61B64, lk.PR_OK)])
    assert page.table.item(0, 0).text() == "已修补"
    assert page.table.horizontalHeaderItem(0).text() == "状态"


def test_patch_refuses_without_image(win, monkeypatch):
    import ui.pages.lk_page as lp
    calls = []
    monkeypatch.setattr(lp, "notify_warning", lambda *a, **k: calls.append(a))
    page = win.tab_lk
    page._img = ""
    page._patch()
    assert calls, "没选镜像时要提示，而不是直接跑"
    assert page._worker is None


def test_patch_refuses_without_category(win, monkeypatch, tmp_path):
    import ui.pages.lk_page as lp
    calls = []
    monkeypatch.setattr(lp, "notify_warning", lambda *a, **k: calls.append(a))
    page = win.tab_lk
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    page._img = str(img)
    for c in (page.chk_lock, page.chk_orange, page.chk_wp):
        c.setChecked(False)
    page._patch()
    assert calls, "一项都没勾时不能生成一个什么都没改的镜像"
    assert page._worker is None


def test_patch_cancel_does_not_start_worker(win, monkeypatch, tmp_path):
    import ui.pages.lk_page as lp
    monkeypatch.setattr(lp, "confirm", lambda *a, **k: False)
    page = win.tab_lk
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    page._img = str(img)
    page.in_out.setText(str(tmp_path))
    page.chk_lock.setChecked(True)
    _tick_all_ack(page)
    page._patch()
    assert page._worker is None
    assert not (tmp_path / "lk_patched.img").exists()


# ---------------- 风险确认门控 ----------------

def _tick_all_ack(page):
    for c in page._ack_checkboxes():
        c.setChecked(True)


def _fresh_page(monkeypatch):
    import ui.pages.lk_page as lp
    got = []
    monkeypatch.setattr(lp, "notify_warning",
                        lambda *a, **k: got.append(("warning",) + a[1:]))
    monkeypatch.setattr(lp, "confirm",
                        lambda *a, **k: got.append(("confirm",) + a[1:]) or True)
    return lp.LkPage(_FakeMain()), got


def test_patch_button_disabled_until_every_acknowledgement_is_ticked(monkeypatch):
    p, _got = _fresh_page(monkeypatch)
    assert not p.btn_patch.isEnabled(), "一条风险都没确认时不能修补"

    p.chk_ack_understand.setChecked(True)
    p.chk_ack_unlocked.setChecked(True)
    assert not p.btn_patch.isEnabled(), "少勾一条仍不能修补"

    p.chk_ack_bl2.setChecked(True)
    assert p.btn_patch.isEnabled()

    p.chk_ack_unlocked.setChecked(False)
    assert not p.btn_patch.isEnabled(), "取消勾选要重新禁用"


def test_patch_refuses_until_acknowledgements_are_ticked(monkeypatch, tmp_path):
    p, got = _fresh_page(monkeypatch)
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    p._img = str(img)
    p.in_out.setText(str(tmp_path))
    _tick_all_ack(p)
    p.chk_ack_unlocked.setChecked(False)

    p._patch()
    assert p._worker is None, "没勾齐风险确认时不能开始修补"
    assert got and got[0][0] == "warning"
    assert "解锁状态" in got[0][2], "提示要指出缺的是哪一条"
    assert not any(g[0] == "confirm" for g in got), "门控要挡在确认框之前"


def test_acknowledgements_are_reset_after_a_patch(monkeypatch, tmp_path):
    p, _got = _fresh_page(monkeypatch)
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    p._img = str(img)
    p.in_out.setText(str(tmp_path))
    _tick_all_ack(p)
    assert p.btn_patch.isEnabled()

    p._on_done(0, "log", [("全局状态读取", "d", 0x61B64, lk.PR_OK)],
               str(tmp_path / "lk_patched.img"), write=True)
    assert not any(c.isChecked() for c in p._ack_checkboxes())
    assert not p.btn_patch.isEnabled(), "一次修补后必须重新确认"


def test_acknowledgements_are_reset_after_a_failed_write(monkeypatch, tmp_path):
    """写盘失败同样要作废确认，否则换个目录再点一次就绕过三条确认。

    用户已经为这一次写入确认过风险；失败后保留勾选，"修补并保存"按钮会随
    失败分支重新变为可用，再点一次直接过确认框。
    """
    p, _got = _fresh_page(monkeypatch)
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    p._img = str(img)
    p.in_out.setText(str(tmp_path))
    _tick_all_ack(p)
    assert p.btn_patch.isEnabled()

    # rc=1 但 ok>0 = 命中却没产出文件（读或写失败）
    p._on_done(1, "错误: 无法写入输出文件: x\n",
               [("全局状态读取", "d", 0x61B64, lk.PR_OK)], "", write=True)

    assert p.lbl_status.text() == "写盘失败，未生成镜像"
    assert not any(c.isChecked() for c in p._ack_checkboxes())
    assert not p.btn_patch.isEnabled(), "失败后必须重新确认风险"


def test_acknowledgements_are_reset_after_a_worker_error(monkeypatch, tmp_path):
    """后台线程抛异常（rc<0）也算一次尝试，同样作废确认。"""
    p, _got = _fresh_page(monkeypatch)
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    p._img = str(img)
    p.in_out.setText(str(tmp_path))
    _tick_all_ack(p)

    p._on_done(-1, "运行出错：boom\n", [], "", write=True)

    assert not any(c.isChecked() for c in p._ack_checkboxes())
    assert not p.btn_patch.isEnabled()


def test_analysis_does_not_consume_acknowledgements(monkeypatch, tmp_path):
    """「分析」不写文件，不该让用户重新勾一遍。"""
    p, _got = _fresh_page(monkeypatch)
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 512)
    p._img = str(img)
    p.in_out.setText(str(tmp_path))
    _tick_all_ack(p)

    p._on_done(0, "log", [("全局状态读取", "d", 0x61B64, lk.PR_OK)],
               "", write=False)

    assert all(c.isChecked() for c in p._ack_checkboxes())
    assert p.btn_patch.isEnabled()


def test_acknowledgements_reset_when_the_image_changes(monkeypatch, tmp_path):
    p, _got = _fresh_page(monkeypatch)
    _tick_all_ack(p)
    assert p.btn_patch.isEnabled()

    import ui.pages.lk_page as lp
    monkeypatch.setattr(lp.theme, "file_dialog",
                        lambda *a, **k: (True, str(tmp_path / "lk.img"), ""))
    p._pick_image()
    assert not any(c.isChecked() for c in p._ack_checkboxes())
    assert not p.btn_patch.isEnabled(), "换镜像后要重新确认风险"


def test_bl2_item_is_skipped_when_the_image_has_no_bl2(monkeypatch, tmp_path):
    p, _got = _fresh_page(monkeypatch)
    p._detect = {"lk": (0x200, 0xE00), "bl2": None}
    p._sync_ack_gate()

    p.chk_ack_understand.setChecked(True)
    p.chk_ack_unlocked.setChecked(True)
    assert p.btn_patch.isEnabled(), "没有 bl2_ext 时不应要求确认 bl2 项"
    assert not p.chk_ack_bl2.isEnabled()
    assert "不含 bl2_ext" in p.chk_ack_bl2.text()

    p._detect = {"lk": (0x200, 0xE00), "bl2": (0x1200, 0xC00)}
    p._sync_ack_gate()
    assert p.chk_ack_bl2.isEnabled()
    assert not p.btn_patch.isEnabled(), "镜像含 bl2_ext 时必须确认这一项"


# ---------------- 结果状态机 ----------------

class _FakeMain:
    def __init__(self):
        self.lines = []

    def append_log(self, text):
        self.lines.append(text)


@pytest.fixture
def page(monkeypatch):
    """独立页面 + 捕获通知，避免 InfoBar 在 offscreen 下真的去建窗口。"""
    import ui.pages.lk_page as lp
    got = []
    monkeypatch.setattr(lp, "notify_success",
                        lambda *a, **k: got.append(("success",) + a[1:]))
    monkeypatch.setattr(lp, "notify_warning",
                        lambda *a, **k: got.append(("warning",) + a[1:]))
    monkeypatch.setattr(lp, "notify_error",
                        lambda *a, **k: got.append(("error",) + a[1:]))
    p = lp.LkPage(_FakeMain())
    p.in_out.setText("/tmp")
    return p, got


def test_done_reports_written_file(page):
    p, got = page
    p._on_done(0, "log", [("全局状态读取", "d", 0x61B64, lk.PR_OK)],
               "/tmp/lk_patched.img", write=True)
    assert p.lbl_status.text() == "已生成：lk_patched.img"
    assert got and got[0][0] == "success"


def test_done_write_failure_is_not_reported_as_analysis(page):
    # process_file 写盘失败返回 rc=1 但 ok>0：页面不能报"分析完成"
    p, got = page
    p._on_done(1, "错误: 无法写入输出文件: /tmp/lk_patched.img\n",
               [("全局状态读取", "d", 0x61B64, lk.PR_OK),
                ("锁定状态检查", "d", 0x12744, lk.PR_OK)],
               "", write=True)
    assert p.lbl_status.text() == "写盘失败，未生成镜像"
    assert got and got[0][0] == "error"
    assert "无法写入输出文件" in got[0][2], "失败原因要进提示，不能只在日志框里"
    assert any("写盘失败" in line for line in p.main.lines), "失败要落到主窗口日志"


def test_done_read_failure_keeps_the_engine_reason(page):
    # 读输入失败同样落在"命中但没产出文件"：提示里要带上引擎给的原因
    p, got = page
    p._on_done(1, "错误: 无法读取文件: /tmp/lk.img\n",
               [("全局状态读取", "d", 0x61B64, lk.PR_OK)], "", write=True)
    assert p.lbl_status.text() == "写盘失败，未生成镜像"
    assert got and got[0][0] == "error"
    assert "无法读取文件" in got[0][2]


def test_done_analysis_mode_stays_analysis(page):
    # 分析模式（write=False）有命中：保持"分析完成"，表格也不能说"已修补"
    p, _got = page
    p._on_done(0, "log", [("全局状态读取", "d", 0x61B64, lk.PR_OK)], "",
               write=False)
    assert p.lbl_status.text() == "分析完成：1 处可修补"
    assert p.table.item(0, 0).text() == "可修补"


def test_done_already_patched(page):
    p, _got = page
    p._on_done(1, "log", [("全局状态读取", "d", 0x61B64, lk.PR_ALREADY)],
               "", write=True)
    assert p.lbl_status.text() == "镜像已修补过，无需重复修补"


def test_done_unsupported_image_warns(page):
    p, got = page
    p._on_done(1, "log", [("免授权深刷", "镜像不含 bl2_ext 分区 (跳过)",
                          0, lk.PR_SKIP)], "", write=True)
    assert p.lbl_status.text() == "未找到可修补的特征"
    assert got and got[0][0] == "warning"


def _pump():
    """等后台线程结束并让排队到主线程的 done/finished 信号真正执行。

    QThread.wait() 只阻塞线程本身，槽函数要等主线程跑一轮事件循环。
    """
    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance()
    for _ in range(3):
        app.processEvents()
        QCoreApplication.sendPostedEvents()


def test_worker_reports_written_only_when_write_succeeded(page, monkeypatch,
                                                          tmp_path):
    # worker 的 written 判定：write and rc==0 才回传路径。用真实返回形状驱动，
    # 不依赖"碰巧能修补的镜像"，也不会碰文件对话框。
    p, _got = page
    img = tmp_path / "lk.img"
    img.write_bytes(b"\x00" * 4096)
    p._img = str(img)
    calls = []

    def fake(path, cats, write=True, stats_out=None, out_path=None):
        calls.append((path, write, out_path))
        stats_out.append(("全局状态读取", "d", 0x61B64, lk.PR_OK))
        if not write:
            return 0, 1, 0, 0, 0
        if out_path and os.path.isdir(os.path.dirname(out_path)):
            with open(out_path, "wb") as f:
                f.write(b"x")
            return 0, 1, 0, 0, 0
        return 1, 1, 0, 0, 0

    monkeypatch.setattr(lk, "process_file", fake)

    p._run(write=False)
    p._worker.wait(10000)
    _pump()
    assert calls[-1][1] is False and calls[-1][2] is None, "分析模式不传输出路径"

    p.in_out.setText(str(tmp_path))
    p._run(write=True)
    p._worker.wait(10000)
    _pump()
    assert (tmp_path / "lk_patched.img").exists()
    assert p.lbl_status.text() == "已生成：lk_patched.img"

    # 输出目录不可写 -> rc=1，页面必须报写盘失败而不是"分析完成"
    p.in_out.setText(str(tmp_path / "no-such-dir"))
    p._run(write=True)
    p._worker.wait(10000)
    _pump()
    assert p.lbl_status.text() == "写盘失败，未生成镜像"
