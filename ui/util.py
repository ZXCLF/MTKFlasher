# -*- coding: utf-8 -*-
"""跨页面共用的小工具：容量格式化、日志清洗与进度正则。

这些函数/常量原先在 6 个页面和 2 个解析模块里各写一份，改一处容易漏。
"""
import re

# ANSI 颜色/控制序列（mtkclient 子进程输出会带）
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
# 进度行里的百分比，如 "12.5%"
PCT_RE = re.compile(r"(\d{1,3})\.\d\s*%")


def hsize(n):
    """人类可读容量：1024 进制，B 取整、其余两位小数，最大到 TB。"""
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" if unit == "B" else "%.2f %s") % (n, unit)
        n /= 1024
    return "%.2f TB" % n
