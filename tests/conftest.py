# -*- coding: utf-8 -*-
"""pytest 全局设置：Qt 测试在无显示环境下也能跑。"""
import os

# 必须在任何 PySide6 导入之前设置；offscreen 插件不需要 X11/Wayland。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
