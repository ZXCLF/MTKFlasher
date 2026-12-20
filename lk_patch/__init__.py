# -*- coding: utf-8 -*-
"""lk_patch — LK 通用修补器。

对 raw lk.img 做 AArch64 指令级修补：按指令语义定位，不依赖固件版本。
纯本地、不碰设备，产出 <镜像>_patched.img。

界面只用到 process_file；其余导出是给测试和命令行用的。解码器之类的内部实现
不在此导出——测试直接 import 实现模块，避免为了测试把私有面变成公开面。
"""
from .lk_universal_patch import (
    MTK_MAGIC,
    PR_ALREADY,
    PR_FAIL,
    PR_OK,
    PR_SKIP,
    find_partition,
    make_out_name,
    process_file,
    run_batch,
)

__all__ = [
    "process_file",
    "run_batch",
    "find_partition",
    "make_out_name",
    "PR_OK",
    "PR_ALREADY",
    "PR_FAIL",
    "PR_SKIP",
    "MTK_MAGIC",
]
