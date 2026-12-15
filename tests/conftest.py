# -*- coding: utf-8 -*-
"""pytest 全局设置：Qt 测试在无显示环境下也能跑。"""
import os

import pytest

# 必须在任何 PySide6 导入之前设置；offscreen 插件不需要 X11/Wayland。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session")
def qapp():
    """整个会话共用一个 QApplication；Qt 不允许重复创建。"""
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def win(qapp):
    """主窗口实例（offscreen）；页面级测试共用，避免重复构建侧栏。"""
    from ui.main import MainWindow
    return MainWindow()
