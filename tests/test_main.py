# -*- coding: utf-8 -*-
"""main.py 的纯逻辑单测（不启动 GUI、不碰设备）。

目前只覆盖 Windows 提权用的参数拼装：拼错会让带空格/反斜杠的路径在
ShellExecuteW 里被拆成多个参数，提权后的进程拿到的就不是原来的路径。
"""
from main import _quote_windows_args


def test_quotes_arguments_with_spaces():
    assert _quote_windows_args(["a b"]) == '"a b"'


def test_escapes_inner_quotes():
    assert _quote_windows_args(['say "hi"']) == '"say \\"hi\\""'


def test_doubles_trailing_backslash_before_the_closing_quote():
    # 只加引号的话，"C:\dir with space\" 的尾随反斜杠会转义掉结束引号，
    # 后面的参数被吞进同一个参数
    assert (_quote_windows_args(["C:\\dir with space\\"])
            == '"C:\\dir with space\\\\"')


def test_leaves_arguments_that_need_no_quoting_alone():
    assert _quote_windows_args(["C:\\x\\", "--flag"]) == "C:\\x\\ --flag"


def test_empty_argument_list():
    assert _quote_windows_args([]) == ""
