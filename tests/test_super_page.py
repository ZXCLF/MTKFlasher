# -*- coding: utf-8 -*-
"""Super 重组页的离线回归（offscreen）。

`_browse_out` 曾按二元组解包 file_dialog(open) 的三元组返回值，点"浏览…"
必抛 ValueError。
"""
import pytest

import ui.pages.super_page as super_page

pytest.importorskip("PySide6")


def test_browse_out_unpacks_three_tuple(win, monkeypatch):
    monkeypatch.setattr(super_page.theme, "file_dialog",
                        lambda *a, **k: (True, "/tmp/preload.img", ""))
    page = win.tab_super
    page._browse_out(page.in_preload, "选择 my_preload 镜像")
    assert page.in_preload.text() == "/tmp/preload.img"


def _prepare_flash(win, monkeypatch, tmp_path, payload):
    """把页面置于"可刷写"状态，返回 (page, 错误收集列表)。"""
    img = tmp_path / "super.img"
    img.write_bytes(payload)
    page = win.tab_super
    page._super_img = str(img)
    win.device_meta["sector_size"] = 4096
    errs = []
    monkeypatch.setattr(super_page, "notify_error", lambda *a, **k: errs.append(a))
    monkeypatch.setattr(super_page, "notify_warning", lambda *a, **k: errs.append(a))
    monkeypatch.setattr(super_page, "confirm", lambda *a, **k: True)
    return page, errs


def test_flash_super_rejects_sparse_image(win, monkeypatch, tmp_path):
    page, errs = _prepare_flash(win, monkeypatch, tmp_path, b"\x00" * 16)
    monkeypatch.setattr(super_page, "is_sparse", lambda p: True)
    page._flash_super()
    assert errs and "sparse" in str(errs[0][1])


def test_flash_super_rejects_image_over_partition_capacity(win, monkeypatch, tmp_path):
    page, errs = _prepare_flash(win, monkeypatch, tmp_path, b"\x00" * 4096)
    monkeypatch.setattr(super_page, "is_sparse", lambda p: False)
    monkeypatch.setattr(win.tab_part, "meta", {"super": {"size": 1024}})
    page._flash_super()
    assert errs and "超过 super 分区容量" in str(errs[0][1])


def test_flash_super_proceeds_when_within_capacity(win, monkeypatch, tmp_path):
    page, errs = _prepare_flash(win, monkeypatch, tmp_path, b"\x00" * 1024)
    monkeypatch.setattr(super_page, "is_sparse", lambda p: False)
    monkeypatch.setattr(win.tab_part, "meta", {"super": {"size": 4096}})
    submitted = []
    monkeypatch.setattr(win, "run_command",
                        lambda args, **k: submitted.append(args) or True)
    page._flash_super()
    assert errs == []
    assert submitted and submitted[0][:2] == ["w", "super"]


@pytest.mark.parametrize("meta", [{}, {"boot": {"size": 4096}},
                                  {"super": {"size": 0}}])
def test_flash_super_refuses_when_super_capacity_unknown(win, monkeypatch,
                                                         tmp_path, meta):
    """分区表里没有 super（或容量为 0）时必须拒绝，不能跳过容量校验。

    cap==0 时无法判断镜像是否超容量，而引擎按分区扇区数写、超出部分静默截断，
    super 内的逻辑分区会全部错位。
    """
    page, errs = _prepare_flash(win, monkeypatch, tmp_path, b"\x00" * 1024)
    monkeypatch.setattr(super_page, "is_sparse", lambda p: False)
    monkeypatch.setattr(win.tab_part, "meta", meta)
    submitted = []
    monkeypatch.setattr(win, "run_command",
                        lambda args, **k: submitted.append(args) or True)
    page._flash_super()
    assert submitted == [], "容量未知时不该提交写入"
    assert errs and "未读到 super 分区容量" in str(errs[0][1])


# ---------------- SuperPackerWorker 子进程 ----------------

def _worker(monkeypatch, tmp_path, script, timeout=30):
    import sys
    path = tmp_path / "packer.py"
    path.write_text(script, encoding="utf-8")
    monkeypatch.setattr(super_page, "SUPER_PACKER_PY", str(path))
    monkeypatch.setattr(super_page.config, "PYTHON_EXE", sys.executable)
    w = super_page.SuperPackerWorker([], cwd=str(tmp_path), timeout=timeout)
    lines, dones = [], []
    w.line.connect(lines.append)
    w.done.connect(lambda rc, text, timed_out: dones.append((rc, text, timed_out)))
    return w, lines, dones


def test_super_packer_worker_streams_output(qapp, monkeypatch, tmp_path):
    w, lines, dones = _worker(
        monkeypatch, tmp_path,
        "print('hello')\nprint('\\x1b[31mred\\x1b[0m')\n")
    w.run()
    qapp.processEvents()

    assert dones and dones[0][0] == 0 and dones[0][2] is False
    assert "hello" in dones[0][1]
    assert any("hello" in line for line in lines)
    assert any("red" in line and "\x1b" not in line for line in lines)


def test_super_packer_worker_timeout_kills_and_reports(qapp, monkeypatch, tmp_path):
    w, lines, dones = _worker(
        monkeypatch, tmp_path,
        "import time\nprint('start', flush=True)\ntime.sleep(30)\n",
        timeout=1)
    w.run()
    qapp.processEvents()

    assert dones and dones[0][0] == -1 and dones[0][2] is True
    assert any("超时" in line for line in lines)


def test_super_packer_worker_stop_kills_process(qapp, monkeypatch, tmp_path):
    w, lines, dones = _worker(
        monkeypatch, tmp_path,
        "import time\nprint('start', flush=True)\ntime.sleep(30)\n",
        timeout=30)
    w.stop()
    w.run()
    qapp.processEvents()

    assert dones and dones[0][0] != 0 and dones[0][2] is False
    assert any("已中止" in line for line in lines)
