# -*- coding: utf-8 -*-
"""页面层的 Qt 冒烟测试（offscreen）。

只覆盖"纯状态 + 表格"这类不弹窗、不碰设备的逻辑：勾选在刷新后保持、
GPT 页容量输入的空值/回填。真实刷写流程仍靠真机回归。
"""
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


def test_gpt_disk_capacity_requires_input(win):
    page = win.tab_gpt
    page.in_disk.setText("")
    assert page._disk_bytes() is None
    page.on_disk_detected(549755813888)
    assert page.in_disk.text() == "549755813888"
    assert page._disk_bytes() == 549755813888
