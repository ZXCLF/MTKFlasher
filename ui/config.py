# -*- coding: utf-8 -*-
"""MTKFlasher 运行环境常量：路径、进程窗口标志。

分层结构：
    ROOT   项目根 MTKFlasher/（含 mtk.py、mtkclient/、data/、ui/）
    WORK   子进程工作目录 / 输出目录（ROOT/data）
"""
import os
import subprocess
import sys

_FROZEN = getattr(sys, "frozen", False)

# 程序版本：窗口标题等界面位置显示用。pyproject.toml 的 version 是打包/发布用的
# 权威值，tests/test_config.py 会校验两者一致——升版本时两处都要改。
APP_VERSION = "0.7.0"

if _FROZEN:
    # 打包运行（PyInstaller）：exe 本身就是入口（main.py 的逻辑也编进 exe），
    # data 作为 exe 的同级目录 —— 稳定、可写、绝不在 _MEIPASS 临时缓存里。
    # onefile 会让每个 mtk 子进程重新解压到临时目录（data 会被清），故打包用 onedir。
    BASE = os.path.dirname(sys.executable)
    ROOT = BASE
    # 只读资源（Loader/payloads 等）由 PyInstaller 解压到 _MEIPASS（onedir 下是稳定的 _internal/）
    RES = getattr(sys, "_MEIPASS", BASE)
else:
    BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ROOT = BASE
    RES = ROOT

MTK_PY = os.path.join(RES, "mtk.py")
SUPER_PACKER_DIR = os.path.join(RES, "oplus_super_packer")
SUPER_PACKER_PY = os.path.join(SUPER_PACKER_DIR, "oplus_super_packer.py")

# super_page 用 `[<python>, oplus_super_packer.py, ...]` 起子进程。源码下用当前解释器；
# 冻结下 sys.executable 是 MTKFlasher.exe（跑不了 .py），改用 PyInstaller onedir 打包时
# 附带的 python.exe（位于 _MEIPASS 根，与 _internal 同级）。若产物没有该解释器，
# SuperPackerWorker 会回退到 `MTKFlasher.exe --super ...`，由 main.py runpy 执行脚本。
if _FROZEN:
    PYTHON_EXE = os.path.join(RES, "python.exe") if os.name == "nt" else os.path.join(RES, "python")
else:
    PYTHON_EXE = sys.executable

# 数据输出目录（读出的分区/日志落这里，不污染程序目录；打包时定位到 exe 旁）
WORK = os.path.join(BASE, "data")
DIR_READ = os.path.join(WORK, "read")
DIR_LOG = os.path.join(WORK, "logs")

# Windows 下隐藏子进程控制台窗口；非 Windows 传空即可
if os.name == "nt":
    CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW
    STARTUPINFO = subprocess.STARTUPINFO()
    STARTUPINFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW
else:
    CREATE_NO_WINDOW = 0
    STARTUPINFO = None


def ensure_dirs():
    for d in (WORK, DIR_READ, DIR_LOG):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            # 不静默：目录不可写时，后面的日志/分区写出会以更晦涩的方式失败。
            print("[MTKFlasher] 无法创建目录 %s：%s" % (d, e), file=sys.stderr)


# DA / Auth 资源目录：mtkclient 把自带 loader 放在 <RES>/mtkclient/Loader/
LOADER_DIR = os.path.join(RES, "mtkclient", "Loader")


def _find_all(patterns, suffix_only=False):
    """在 Loader 目录按优先级/文件名排序返回所有命中的绝对路径。"""
    try:
        if not os.path.isdir(LOADER_DIR):
            return []
        names = sorted(os.listdir(LOADER_DIR))
        found = []
        seen = set()
        for pat in patterns:
            for n in names:
                low = n.lower()
                if suffix_only:
                    if not low.endswith(pat.lower()):
                        continue
                elif pat.lower() not in low:
                    continue
                p = os.path.join(LOADER_DIR, n)
                if n not in seen and os.path.isfile(p):
                    seen.add(n)
                    found.append(p)
        return found
    except Exception:
        pass
    return []


def _find_one(patterns, suffix_only=False):
    """按优先级返回第一个命中；排序保证同一目录下结果可复现。"""
    found = _find_all(patterns, suffix_only=suffix_only)
    return found[0] if found else ""


def autodetect_da():
    """自动探测 DA loader：优先 OPLUS/机型专用 DA，其次 AllInOne 通用 DA。"""
    return _find_one(["OPLUS_DA", "oplus_da", "AllInOne_DA", "allinone_da"])


def autodetect_da_all():
    """返回全部 DA 候选（供 UI 提示多个候选）。"""
    return _find_all(["OPLUS_DA", "oplus_da", "AllInOne_DA", "allinone_da"])


def autodetect_auth():
    """自动探测 SLA/DAA 认证文件（mt6991 等机型握手必需）。"""
    return _find_one([".auth"], suffix_only=True)


def autodetect_auth_all():
    """返回全部 Auth 候选（供 UI 提示多个候选）。"""
    return _find_all([".auth"], suffix_only=True)
