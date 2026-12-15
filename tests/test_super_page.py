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
