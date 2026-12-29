# -*- coding: utf-8 -*-
"""payload 解包页接入主窗口全局进度条的回归测试。"""
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, Signal

import ui.pages.payload_page as payload_page


def test_payload_progress_uses_global_bar(win, monkeypatch):
    page = win.tab_payload
    monkeypatch.setattr(payload_page, "notify_success", lambda *a, **k: None)
    monkeypatch.setattr(payload_page, "notify_error", lambda *a, **k: None)

    page._on_progress(50, 100, "system")
    assert win.progress.value() == 50
    assert "system" in win.lbl_op.text()
    assert win.lbl_pct.text() == "50%"

    page._on_done(0, "ok", ["system.img"])
    assert win.progress.value() == 100
    assert "system.img" not in win.lbl_op.text()


def test_start_extract_occupies_global_busy_and_releases(
        win, monkeypatch, tmp_path):
    class FakeWorker(QObject):
        progress = Signal(int, int, str)
        done = Signal(int, str, list)

        def __init__(self, source, out_dir, names, workers, headers=None,
                     parent=None):
            super().__init__()
            self.source = source
            self.out_dir = out_dir
            self.names = names
            self.workers = workers

        def start(self):
            pass

        def cancel(self):
            pass

    page = win.tab_payload
    page._payload_source = "payload.bin"
    page.in_out.setText(str(tmp_path))
    page.in_workers.setText("1")
    monkeypatch.setattr(page, "_selected_names", lambda: ["system"])
    monkeypatch.setattr(page, "_selected_total_bytes", lambda names: 4096)
    monkeypatch.setattr(payload_page, "PayloadWorker", FakeWorker)
    monkeypatch.setattr(payload_page, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(payload_page, "notify_success", lambda *a, **k: None)
    monkeypatch.setattr(payload_page, "notify_warning", lambda *a, **k: None)
    monkeypatch.setattr(payload_page, "notify_error", lambda *a, **k: None)

    page._start_extract()
    assert win.busy is True
    assert page._local_task is True
    assert win.progress.value() == 0

    page._on_progress(50, 100, "system")
    assert win.progress.value() == 50

    page._on_done(0, "ok", [str(tmp_path / "system.img")])
    assert win.busy is False
    assert page._local_task is False
    assert win.progress.value() == 100


def test_start_extract_does_not_run_when_global_busy(
        win, monkeypatch, tmp_path):
    page = win.tab_payload
    page._payload_source = "payload.bin"
    page.in_out.setText(str(tmp_path))
    monkeypatch.setattr(page, "_selected_names", lambda: ["system"])
    monkeypatch.setattr(page, "_selected_total_bytes", lambda names: 4096)
    monkeypatch.setattr(payload_page, "confirm", lambda *a, **k: True)
    warnings = []
    monkeypatch.setattr(payload_page, "notify_warning",
                        lambda *a, **k: warnings.append(a))
    monkeypatch.setattr(win, "begin_local_task", lambda label: False)

    page._start_extract()
    assert page._worker is None
    assert page._local_task is False
    assert warnings


def test_main_abort_stops_payload_extraction(win, monkeypatch):
    page = win.tab_payload
    page._worker = object()
    called = []
    monkeypatch.setattr(page, "_abort", lambda: called.append(True))
    win.busy = True
    win._cur_kind = None
    win.abort()

    assert called == [True]
    assert win.busy is True
