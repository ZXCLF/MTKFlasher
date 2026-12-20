#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LK 通用修补器（vendored）。

改动：
    process_file() 增加 write / stats_out / out_path 参数。修补逻辑、特征匹配、
    指令解码与上游逐字一致。

用法:
    python lk-universal-patch.py [镜像1 镜像2 ...]

无参数时进入交互输入; 有参数时按批量模式处理。

"""

import sys

# ============================================================
# 常量与类型辅助
# ============================================================

U32_MASK = 0xFFFFFFFF
U64_MASK = 0xFFFFFFFFFFFFFFFF

MTK_MAGIC = 0x58881688

PR_OK = 1
PR_ALREADY = 0
PR_FAIL = -1
PR_SKIP = -2

RET_INSN = 0xD65F03C0
MOV_W0_0 = 0x52800000
MOV_X0_0 = 0xD2800000


def to_i32(x):
    x &= U32_MASK
    if x & 0x80000000:
        return x - 0x100000000
    return x


def shl32(value, count):
    return (value << (count & 31)) & U32_MASK


def sext(v, bits):
    if v & (1 << (bits - 1)):
        v -= (1 << bits)
    return v


def hex0(v):
    v &= U64_MASK
    if v == 0:
        return "0"
    return "0x%x" % v


def pad16(name):
    raw = name.encode("utf-8")
    if len(raw) >= 16:
        return name
    return name + " " * (16 - len(raw))


def init_console():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="surrogateescape")
        sys.stderr.reconfigure(encoding="utf-8", errors="surrogateescape")
    except Exception:
        pass


def out(text, flush=False):
    sys.stdout.write(text)
    if flush:
        sys.stdout.flush()


def fgets(limit):
    data = sys.stdin.buffer.readline(limit - 1)
    if data == b"":
        return None
    nul = data.find(b"\x00")
    if nul != -1:
        data = data[:nul]
    return data.decode("utf-8", "surrogateescape")


def trim(s):
    return s.strip(" \t\r\n")


def press_enter():
    out("\n按回车键退出...", flush=True)
    while True:
        ch = sys.stdin.buffer.read(1)
        if ch == b"" or ch == b"\n":
            break


def open_file_read(path):
    try:
        return open(path, "rb")
    except OSError:
        return None


def read_file(path):
    f = open_file_read(path)
    if f is None:
        return None
    try:
        f.seek(0, 2)
        sz = f.tell()
        f.seek(0)
        if sz <= 0:
            return None
        data = f.read(sz)
    except OSError:
        return None
    finally:
        f.close()
    if len(data) != sz:
        return None
    return bytearray(data)


def write_file(path, data):
    try:
        f = open(path, "wb")
    except OSError:
        return False
    try:
        n = f.write(data)
    except OSError:
        return False
    finally:
        f.close()
    return n == len(data)


def make_out_name(inp):
    dot = inp.rfind(".")
    slash = max(inp.rfind("/"), inp.rfind("\\"))
    if dot != -1 and (slash == -1 or dot > slash):
        return inp[:dot] + "_patched" + inp[dot:]
    return inp + "_patched"

class Region:

    __slots__ = ("img", "base", "length", "data", "u32", "u32_len")

    def __init__(self, img, base, length):
        self.img = img
        self.base = base
        self.length = length
        self.data = memoryview(img)[base:base + length]
        if base % 4 == 0:
            avail = len(img) - base
            aligned = avail & ~3
            if aligned:
                self.u32 = memoryview(img)[base:base + aligned].cast("I")
                self.u32_len = len(self.u32)
            else:
                self.u32 = None
                self.u32_len = 0
        else:
            self.u32 = None
            self.u32_len = 0


def rd32(reg, off):
    u = reg.u32
    if u is not None:
        idx = off >> 2
        if idx < reg.u32_len:
            return u[idx]
        return 0
    # 区域起点未按 4 字节对齐时的回退路径
    abs_off = reg.base + off
    b = reg.img
    if abs_off + 4 <= len(b):
        return (b[abs_off] | (b[abs_off + 1] << 8) |
                (b[abs_off + 2] << 16) | (b[abs_off + 3] << 24))
    return 0


def wr32(reg, off, v):
    v &= U32_MASK
    u = reg.u32
    if u is not None:
        idx = off >> 2
        if idx < reg.u32_len:
            u[idx] = v
            return
        return
    abs_off = reg.base + off
    b = reg.img
    if abs_off + 4 <= len(b):
        b[abs_off] = v & 0xFF
        b[abs_off + 1] = (v >> 8) & 0xFF
        b[abs_off + 2] = (v >> 16) & 0xFF
        b[abs_off + 3] = (v >> 24) & 0xFF



# MTK 分区容器识别
def find_partition(img, want):
    """查找 MTK 分区头"""
    n = len(img)
    if n < 0x200:
        return None
    aligned = n & ~3
    if aligned == 0:
        return None
    u32 = memoryview(img)[:aligned].cast("I")
    want_b = want.encode("utf-8")
    off = 0
    while off + 0x200 <= n:
        if u32[off >> 2] != MTK_MAGIC:
            off += 4
            continue
        raw_name = img[off + 8:off + 40]
        nul = raw_name.find(b"\x00")
        if nul != -1:
            raw_name = raw_name[:nul]
        if raw_name != want_b:
            off += 4
            continue
        dsize = u32[(off + 4) >> 2]
        dsize_ext = u32[(off + 0x48) >> 2]
        dsize64 = (dsize_ext << 32) | dsize
        hdr_size = u32[(off + 0x34) >> 2]
        if hdr_size == 0 or hdr_size > 0x1000:
            hdr_size = 0x200
        if dsize64 == 0 or off + hdr_size + dsize64 > n:
            off += 4
            continue
        return (off + hdr_size, dsize64)
    return None

# 语义判定
def is_bl(v):
    return (v & 0xFC000000) == 0x94000000


def is_b(v):
    return (v & 0xFC000000) == 0x14000000


def is_bcond(v):
    return (v & 0xFF000010) == 0x54000000


def dec_adrp_rd(v):
    if (v & 0x9F000000) != 0x90000000:
        return None
    return (v & 0x1F,)


def is_pacia(v):
    return v == 0xD503233F


def dec_stp_x29x30_pre(v):
    if (v & 0xFFC00000) != 0xA9800000:
        return None
    if (v & 0x1F) != 29 or ((v >> 10) & 0x1F) != 30:
        return None
    i7 = sext((v >> 15) & 0x7F, 7)
    return (i7 * 8,)


def dec_stp_x29x30_off(v):
    if (v & 0xFFC00000) != 0xA9000000:
        return None
    if (v & 0x1F) != 29 or ((v >> 10) & 0x1F) != 30:
        return None
    return (((v >> 15) & 0x7F) * 8,)


def dec_sub_sp_imm(v):
    if (v & 0xFF8003FF) != 0xD10003FF:
        return None
    return (to_i32(shl32((v >> 10) & 0xFFF, ((v >> 22) & 3) * 12)),)


def dec_cmp_w_imm(v):
    if (v & 0x7F000000) != 0x71000000:
        return None
    if (v & 0x1F) != 31:
        return None
    rn = (v >> 5) & 0x1F
    imm = to_i32(shl32((v >> 10) & 0xFFF, ((v >> 22) & 3) * 12))
    return (rn, imm)


def dec_mov_w_imm(v):
    if (v & 0x80000000) != 0:
        return None
    if (v & 0x7F800000) != 0x52800000:
        return None
    rd = v & 0x1F
    imm = to_i32(shl32((v >> 5) & 0xFFFF, ((v >> 21) & 3) * 16))
    return (rd, imm)


def dec_movk_w(v):
    if (v & 0x80000000) != 0:
        return None
    if (v & 0x7F800000) != 0x72800000:
        return None
    rd = v & 0x1F
    imm = to_i32(shl32((v >> 5) & 0xFFFF, ((v >> 21) & 3) * 16))
    return (rd, imm)


def dec_csel_x_eq(v):
    if (v & 0x7FE00C00) != 0x1A800000:
        return None
    if ((v >> 12) & 0xF) != 0:
        return None
    rd = v & 0x1F
    rn = (v >> 5) & 0x1F
    rm = (v >> 16) & 0x1F
    sf = (v >> 31) & 1
    return (rd, rn, rm, sf)


def dec_cset_w(v):
    if (v & 0x7FE00C00) != 0x1A800400:
        return None
    if ((v >> 5) & 0x1F) != 31 or ((v >> 16) & 0x1F) != 31:
        return None
    rd = v & 0x1F
    cond = (v >> 12) & 0xF
    return (rd, cond)


def is_and_w0_w0_imm(v):
    if (v & 0x7F000000) != 0x12000000:
        return False
    if (v & 0x3FF) != 0:
        return False
    return True


def dec_ldr_w_imm(v):
    if (v & 0xFFC00000) != 0xB9400000:
        return None
    return (v & 0x1F, (v >> 5) & 0x1F, (v >> 10) & 0xFFF)


def dec_ldrsw_x_imm(v):
    if (v & 0xFFC00000) != 0xB9800000:
        return None
    return (v & 0x1F, (v >> 5) & 0x1F, (v >> 10) & 0xFFF)


def dec_str_w_imm(v):
    if (v & 0xFFC00000) != 0xB9000000:
        return None
    return (v & 0x1F, (v >> 5) & 0x1F, (v >> 10) & 0xFFF)


def dec_add_x_imm(v):
    if (v & 0x9F000000) != 0x91000000:
        return None
    rd = v & 0x1F
    rn = (v >> 5) & 0x1F
    imm = to_i32(shl32((v >> 10) & 0xFFF, ((v >> 22) & 3) * 12))
    return (rd, rn, imm)


def dec_add_w_imm(v):
    if (v & 0x7F000000) != 0x11000000:
        return None
    rd = v & 0x1F
    rn = (v >> 5) & 0x1F
    imm = to_i32(shl32((v >> 10) & 0xFFF, ((v >> 22) & 3) * 12))
    return (rd, rn, imm)


def note_result(stats, name, desc, at, result):
    stats.append((name, desc, at & U64_MASK, result))


def note_fail(stats, name, desc):
    note_result(stats, name, desc, 0, PR_FAIL)


def stub_function(reg, off):
    n = reg.length
    if off + 8 > n:
        return PR_FAIL
    i0 = rd32(reg, off)
    hdr_ok = False
    if dec_stp_x29x30_pre(i0) is not None or is_pacia(i0):
        hdr_ok = True
    elif dec_sub_sp_imm(i0) is not None:
        if dec_stp_x29x30_off(rd32(reg, off + 4)) is not None:
            hdr_ok = True
    if not hdr_ok:
        i1 = rd32(reg, off + 4)
        if i1 == RET_INSN and (i0 == MOV_W0_0 or i0 == MOV_X0_0):
            return PR_ALREADY
        return PR_FAIL
    i1 = rd32(reg, off + 4)
    if (i0 == MOV_W0_0 or i0 == MOV_X0_0) and i1 == RET_INSN:
        return PR_ALREADY
    wr32(reg, off, MOV_W0_0)
    wr32(reg, off + 4, RET_INSN)
    return PR_OK


def scan_function_starts(reg, out_list):
    n = reg.length
    off = 0
    while off + 4 <= n:
        v = rd32(reg, off)
        if dec_stp_x29x30_pre(v) is not None or is_pacia(v):
            out_list.append(off)
            off += 4
            continue
        if dec_sub_sp_imm(v) is not None:
            prev_hdr = False
            if off >= 4:
                pv = rd32(reg, off - 4)
                prev_hdr = (is_pacia(pv) or
                            dec_stp_x29x30_pre(pv) is not None)
            if not prev_hdr:
                out_list.append(off)
        off += 4


def find_function_start(reg, from_off):
    """从引用点向前找最近函数头; 未找到返回 -1。"""
    n = reg.length
    fn = from_off
    while True:
        v = rd32(reg, fn)
        if dec_stp_x29x30_pre(v) is not None or is_pacia(v):
            return fn
        if dec_sub_sp_imm(v) is not None:
            prev_hdr = False
            if fn >= 4:
                pv = rd32(reg, fn - 4)
                prev_hdr = (is_pacia(pv) or
                            dec_stp_x29x30_pre(pv) is not None)
            if not prev_hdr:
                return fn
        if fn + 8 <= n and rd32(reg, fn + 4) == RET_INSN:
            if v == MOV_X0_0:
                return fn
            if v == MOV_W0_0 and fn >= 8:
                a2 = rd32(reg, fn - 4)
                a3 = rd32(reg, fn - 8)
                if (a2 & 0xFFC00000) == 0xB9000000 and \
                        (a3 & 0x7F800000) == 0x52800000:
                    return fn - 8
        if fn == 0 or from_off - fn > 0x600:
            break
        fn -= 4
    return -1


def find_string_refs(reg, str_off, refs):
    data = reg.data
    n = reg.length
    seg = str_off
    while seg > 0 and 0x20 <= data[seg - 1] <= 0x7E:
        seg -= 1
    for base_off in (str_off, seg):
        page = base_off & ~0xFFF
        pgoff = base_off & 0xFFF
        off = 0
        while off + 8 <= n:
            v = rd32(reg, off)
            if (v & 0x9F000000) != 0x90000000:
                off += 4
                continue
            rd = v & 0x1F
            immlo = (v >> 29) & 3
            immhi = (v >> 5) & 0x7FFFF
            imm = sext((immhi << 2) | immlo, 21) << 12
            pg = (off & ~0xFFF) + imm
            if pg != page:
                off += 4
                continue
            for j in range(1, 11):
                a = off + j * 4
                if a + 4 > n:
                    break
                w = rd32(reg, a)
                d = dec_add_x_imm(w)
                if d is None:
                    d = dec_add_w_imm(w)
                if d is not None and d[1] == rd and d[2] == pgoff:
                    refs.append(a)
                    break
            off += 4
    if len(refs) > 1:
        refs[:] = sorted(set(refs))


def locate_string(reg, needle):
    """在区域中精确查找字符串, 返回相对偏移或 None。"""
    if isinstance(needle, str):
        needle = needle.encode("utf-8")
    pos = reg.data.tobytes().find(needle)
    if pos == -1:
        return None
    return pos


def norm_str(b):
    res = bytearray()
    for c in b:
        if 48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122:
            if 65 <= c <= 90:
                c += 32
            res.append(c)
    return bytes(res)


def locate_string_fuzzy(reg, needle):
    off = locate_string(reg, needle)
    if off is not None:
        return off
    if isinstance(needle, str):
        needle = needle.encode("utf-8")
    n2 = norm_str(needle)
    if len(n2) < 6:
        return None
    data = reg.data
    n = reg.length
    i = 0
    while i < n:
        if data[i] < 0x20 or data[i] > 0x7E:
            i += 1
            continue
        j = i
        while j < n and 0x20 <= data[j] <= 0x7E:
            j += 1
        if j - i >= 8:
            cn = norm_str(bytes(data[i:j]))
            if n2 in cn:
                dl = len(cn) - len(n2)
                if dl < 0:
                    dl = -dl
                if dl <= 8:
                    return i
        i = j
    return None


def locate_string_any(reg, needles):
    for needle in needles:
        off = locate_string(reg, needle)
        if off is not None:
            return off
    for needle in needles:
        off = locate_string_fuzzy(reg, needle)
        if off is not None:
            return off
    return None


def state_read_reg(v):
    d = dec_ldr_w_imm(v)
    if d is not None:
        return d[0]
    d = dec_ldrsw_x_imm(v)
    if d is not None:
        return d[0]
    d = dec_mov_w_imm(v)
    if d is not None:
        return d[0]
    return -1


def patch_state_zero(reg, at):
    if at + 4 > reg.length:
        return PR_FAIL
    rt = state_read_reg(rd32(reg, at))
    if rt < 0:
        return PR_FAIL
    rep = MOV_W0_0 | rt
    if rd32(reg, at) == rep:
        return PR_ALREADY
    wr32(reg, at, rep)
    return PR_OK


def find_fn_by_string(reg, needles):
    str_off = locate_string_any(reg, needles)
    if str_off is None:
        return 0
    refs = []
    find_string_refs(reg, str_off, refs)
    for r in refs:
        fn = find_function_start(reg, r)
        if fn != -1:
            return fn
    return 0


# ============================================================
# 语义定位器
#   type: 0=锁定状态bl  1=全局状态ldr  2=SMC查询函数头  3=寄存器查询函数头
#         4=img_auth函数头  5=UFS门控ldr  6=orange函数头  7=verifiedboot函数头
# ============================================================


def locate_lock_state(reg, found):
    n = reg.length

    # bl 查询型: 函数头后 bl; cmp w0,#3; b.hi
    starts = []
    scan_function_starts(reg, starts)
    for s in starts:
        for i in range(1, 9):
            a = s + i * 4
            if a + 12 > n:
                break
            if not is_bl(rd32(reg, a)):
                continue
            c2 = dec_cmp_w_imm(rd32(reg, a + 4))
            c3 = rd32(reg, a + 8)
            if (c2 is not None and c2[1] == 3 and c2[0] == 0 and
                    is_bcond(c3) and (c3 & 0xF) == 0x8):
                found.append((a, 0))
                break

    # 直接读全局型 (新固件): adrp; ldr/ldrsw xN,[xN,#imm]; cmp wN,#3; b.hi
    if not found:
        off = 4
        while off + 12 <= n:
            v = rd32(reg, off)
            d = dec_ldr_w_imm(v)
            is_ldr = d is not None
            if not is_ldr:
                d = dec_ldrsw_x_imm(v)
                if d is not None:
                    is_ldr = True
            if is_ldr:
                rt, rn = d[0], d[1]
            else:
                m = dec_mov_w_imm(v)
                if m is None:
                    off += 4
                    continue
                rt, immv = m
                if immv != 0:
                    off += 4
                    continue
                rn = -1
            adrp = dec_adrp_rd(rd32(reg, off - 4))
            if adrp is None or adrp[0] != (rn if is_ldr else rt):
                off += 4
                continue
            c2 = dec_cmp_w_imm(rd32(reg, off + 4))
            if c2 is not None and c2[1] == 3 and c2[0] == rt:
                c3 = rd32(reg, off + 8)
                if is_bcond(c3) and (c3 & 0xF) == 0x8:
                    found.append((off, 9))
                    break
            off += 4

    # 枚举分发型: ldr 全局; 随后 >=3 个同寄存器 cmp wN,#imm
    if not found:
        off = 4
        while off + 12 <= n:
            v = rd32(reg, off)
            d = dec_ldr_w_imm(v)
            is_ldr = d is not None
            if not is_ldr:
                d = dec_ldrsw_x_imm(v)
                if d is not None:
                    is_ldr = True
            if is_ldr:
                rt, rn = d[0], d[1]
            else:
                m = dec_mov_w_imm(v)
                if m is None:
                    off += 4
                    continue
                rt, immv = m
                if immv != 0:
                    off += 4
                    continue
                rn = -1
            adrp = dec_adrp_rd(rd32(reg, off - 4))
            if adrp is None or adrp[0] != (rn if is_ldr else rt):
                off += 4
                continue
            cmps = 0
            for j in range(1, 13):
                a = off + j * 4
                if a + 4 > n:
                    break
                w = rd32(reg, a)
                c3 = dec_cmp_w_imm(w)
                if c3 is not None and c3[0] == rt:
                    cmps += 1
                    continue
                d2 = (dec_ldr_w_imm(w) or dec_ldrsw_x_imm(w) or
                      dec_mov_w_imm(w) or dec_add_w_imm(w))
                if d2 is not None and d2[0] == rt:
                    cmps = 0
                    break
            if cmps >= 3:
                found.append((off, 9))
                break
            off += 4


def locate_global_state(reg, found):
    n = reg.length
    off = 4
    while off + 12 <= n:
        v = rd32(reg, off)
        d = dec_ldr_w_imm(v)
        is_ldr = d is not None
        if not is_ldr:
            d = dec_ldrsw_x_imm(v)
            if d is not None:
                is_ldr = True
        if is_ldr:
            rt, rn = d[0], d[1]
        else:
            m = dec_mov_w_imm(v)
            if m is None:
                off += 4
                continue
            rt, immv = m
            if immv != 0:
                off += 4
                continue
            rn = -1
        adrp = dec_adrp_rd(rd32(reg, off - 4))
        if adrp is None or adrp[0] != (rn if is_ldr else rt):
            off += 4
            continue
        # 标准型: ldr; cmp wN,#3; b.hi
        c2 = dec_cmp_w_imm(rd32(reg, off + 4))
        if c2 is not None and c2[1] == 3 and c2[0] == rt:
            c3 = rd32(reg, off + 8)
            if is_bcond(c3) and (c3 & 0xF) == 0x8:
                found.append((off, 1))
                return
        # switch 型: ldr 后 <=12 条内 >=3 个同寄存器 cmp wN,#imm
        cmps = 0
        for j in range(1, 13):
            a = off + j * 4
            if a + 4 > n:
                break
            w = rd32(reg, a)
            c3 = dec_cmp_w_imm(w)
            if c3 is not None and c3[0] == rt:
                cmps += 1
                continue
            d2 = (dec_ldr_w_imm(w) or dec_ldrsw_x_imm(w) or
                  dec_mov_w_imm(w) or dec_add_w_imm(w))
            if d2 is not None and d2[0] == rt:
                cmps = 0
                break
        if cmps >= 3:
            found.append((off, 1))
            return
        off += 4


def locate_rpmb_read(reg, found):
    n = reg.length
    off = 4
    while off + 32 <= n:
        m = dec_mov_w_imm(rd32(reg, off))
        if m is None or m[1] != 1:
            off += 4
            continue
        rn1 = m[0]
        add = dec_add_x_imm(rd32(reg, off + 4))
        if add is None or add[1] != 31:
            off += 4
            continue
        radd, immadd = add[0], add[2]
        st = dec_str_w_imm(rd32(reg, off + 8))
        if st is None:
            off += 4
            continue
        rt2, rn2, i2 = st
        if (rt2 != rn1 or not (rn2 == 31 or rn2 == radd) or
                (i2 * 4) & U32_MASK != (immadd & U32_MASK)):
            off += 4
            continue
        if not is_bl(rd32(reg, off + 12)):
            off += 4
            continue
        found_seq = False
        for j in range(1, 7):
            a = off + 12 + j * 4
            if a + 12 > n:
                break
            ld = dec_ldr_w_imm(rd32(reg, a))
            if ld is None:
                continue
            rk, rn4, i4 = ld
            if not (rn4 == 31 or rn4 == radd) or \
                    ((i4 * 4) & U32_MASK) != (immadd & U32_MASK):
                continue
            c = dec_cmp_w_imm(rd32(reg, a + 4))
            if c is None or c[1] != 0:
                continue
            cs = dec_cset_w(rd32(reg, a + 8))
            if cs is None or cs[0] != 0:
                continue
            found_seq = True
            break
        if not found_seq:
            off += 4
            continue
        blv = rd32(reg, off + 12)
        tgt = (off + 12 + (sext(blv & 0x3FFFFFF, 26) << 2)) & U64_MASK
        found.append((tgt, 10))
        return


def locate_csel_param(reg, found):
    n = reg.length
    off = 4
    while off + 16 <= n:
        c = dec_cmp_w_imm(rd32(reg, off))
        if c is None or c[1] != 0:
            off += 4
            continue
        v1 = rd32(reg, off + 4)
        cs = dec_csel_x_eq(v1)
        done = False
        if cs is None:
            done = ((v1 & 0xFFE0FFE0) == 0xAA0003E0 or
                    (v1 & 0xFFE0FFE0) == 0x2A0003E0)
        if cs is None and not done:
            off += 4
            continue
        v2 = rd32(reg, off + 8)
        if (v2 & 0xFFE00000) != 0xAA000000:
            off += 4
            continue
        if (v2 & 0x1F) != 0:
            off += 4
            continue
        if not is_bl(rd32(reg, off + 12)):
            off += 4
            continue
        found.append((off + 4, 11))
        return


def locate_state_write(reg, found):
    n = reg.length
    off = 4
    while off + 12 <= n:
        c = dec_cmp_w_imm(rd32(reg, off))
        if c is None or c[1] != 3:
            off += 4
            continue
        cs = dec_cset_w(rd32(reg, off + 4))
        if cs is None:
            off += 4
            continue
        rd = cs[0]
        v3 = rd32(reg, off + 8)
        if (v3 & 0xFFC00000) != 0xB9000000:
            off += 4
            continue
        if ((v3 >> 5) & 0x1F) == 31 or (v3 & 0x1F) != rd:
            off += 4
            continue
        fn = find_function_start(reg, off)
        if fn != -1:
            if fn >= 4 and is_pacia(rd32(reg, fn - 4)):
                fn -= 4
            found.append((fn, 12))
            return
        off += 4


def locate_bl2_sec(reg, found):
    n = reg.length
    off = 0
    while off + 20 <= n:
        st = dec_stp_x29x30_pre(rd32(reg, off))
        if st is None or st[0] != -0x10:
            off += 4
            continue
        add = dec_add_x_imm(rd32(reg, off + 4))
        if add is None or add[1] != 31 or add[2] != 0:
            off += 4
            continue
        if not is_bl(rd32(reg, off + 8)):
            off += 4
            continue
        if not is_bl(rd32(reg, off + 12)):
            off += 4
            continue
        if not is_and_w0_w0_imm(rd32(reg, off + 16)):
            off += 4
            continue
        blv = rd32(reg, off + 12)
        tgt = (off + 12 + (sext(blv & 0x3FFFFFF, 26) << 2)) & U64_MASK
        found.append((tgt, 14))
        return


def locate_ufs_swp(reg, found):
    n = reg.length

    def add(a, t):
        for item in found:
            if item[0] == a:
                return
        found.append((a, t))

    # ioctl 参数清零
    off = 4
    while off + 8 <= n:
        m = dec_mov_w_imm(rd32(reg, off))
        if m is None or m[1] != 0x120 or m[0] != 0:
            off += 4
            continue
        for j in range(1, 9):
            mk = dec_movk_w(rd32(reg, off + j * 4))
            if mk is None:
                continue
            r2, im2 = mk
            if (im2 & U32_MASK) != 0xC2000000 or r2 != 0:
                continue
            for k in range(1, j):
                a = off + k * 4
                ld = dec_ldr_w_imm(rd32(reg, a))
                if (ld is not None and ld[0] == 2) or rd32(reg, a) == 0x52800002:
                    add(a, 15)
                    break
            for k in range(1, j):
                a = off + k * 4
                ld = dec_ldrsw_x_imm(rd32(reg, a))
                if ld is not None and ld[0] == 1 and ld[1] == 31:
                    add(a, 5)
            break
        off += 4

    off = 4
    while off + 8 <= n:
        m = dec_mov_w_imm(rd32(reg, off))
        if m is None or m[1] != 0x120 or m[0] != 0:
            off += 4
            continue
        movk_at = 0
        for j in range(1, 7):
            mk = dec_movk_w(rd32(reg, off + j * 4))
            if mk is not None and (mk[1] & U32_MASK) == 0xC2000000 and mk[0] == 0:
                movk_at = off + j * 4
                break
        if movk_at == 0:
            off += 4
            continue
        for k in range(1, 13):
            a = movk_at - k * 4
            if a + 8 > n or a < 4:
                break
            vv = rd32(reg, a)
            rt = 0
            ld = dec_ldr_w_imm(vv)
            isldr = ld is not None and ld[1] == 31
            ismov1 = False
            if not isldr:
                mw = dec_mov_w_imm(vv)
                if mw is not None and mw[1] == 1:
                    ismov1 = True
                    rt = mw[0]
            if isldr:
                rt = ld[0]
            if not isldr and not ismov1:
                continue
            c = rd32(reg, a + 4)
            if (c & 0x7F000000) == 0x34000000 and (c & 0x1F) == rt:
                add(a, 5)
        off += 4

    off = 0
    while off + 8 <= n:
        m = dec_mov_w_imm(rd32(reg, off))
        if m is None or m[1] != 0x120 or m[0] != 0:
            off += 4
            continue
        mk = dec_movk_w(rd32(reg, off + 4))
        if mk is None or (mk[1] & U32_MASK) != 0xC2000000 or mk[0] != 0:
            off += 4
            continue
        for j in range(2, 17):
            a = off + j * 4
            if a + 8 > n:
                break
            v = rd32(reg, a)
            rt = 0
            ld = dec_ldr_w_imm(v)
            isldr = ld is not None and ld[1] == 31
            ismov1 = False
            if not isldr:
                mw = dec_mov_w_imm(v)
                if mw is not None and mw[1] == 1:
                    ismov1 = True
                    rt = mw[0]
            if isldr:
                rt = ld[0]
            if not isldr and not ismov1:
                continue
            c = rd32(reg, a + 4)
            if (c & 0x7F000000) == 0x34000000 and (c & 0x1F) == rt:
                add(a, 5)
        off += 4


def scan_orange_candidates(reg, uncond_done, out_list):
    n = reg.length

    def from_global_state(off, rn):
        for k in range(1, 9):
            if off < k * 4:
                break
            w = rd32(reg, off - k * 4)
            is_ldr = False
            rn2 = -1
            ld = dec_ldr_w_imm(w)
            if ld is not None and ld[0] == rn:
                is_ldr = True
                rn2 = ld[1]
            else:
                ls = dec_ldrsw_x_imm(w)
                if ls is not None and ls[0] == rn:
                    is_ldr = True
                    rn2 = ls[1]
            if not is_ldr:
                continue
            if off < (k + 1) * 4:
                break
            a = rd32(reg, off - (k + 1) * 4)
            ad = dec_adrp_rd(a)
            if ad is not None and ad[0] == rn2:
                return True
            break
        return False

    off = 4
    while off + 12 <= n:
        c = dec_cmp_w_imm(rd32(reg, off))
        if c is None or c[1] != 2:
            off += 4
            continue
        rn = c[0]
        b = rd32(reg, off + 4)
        if uncond_done:
            if not is_b(b):
                off += 4
                continue
        else:
            if not is_bcond(b) or (b & 0xF) == 0:
                off += 4
                continue
        if not from_global_state(off, rn):
            off += 4
            continue
        v8 = rd32(reg, off + 8)
        hdr_after = (is_pacia(v8) or
                     dec_stp_x29x30_pre(v8) is not None)
        has_cmp1 = False
        has_green_b = False
        for k in range(1, 7):
            if off < k * 4:
                break
            w = rd32(reg, off - k * 4)
            c1 = dec_cmp_w_imm(w)
            if c1 is not None and c1[1] == 1 and c1[0] == rn:
                has_cmp1 = True
            if is_b(w):
                has_green_b = True
        if has_cmp1 and (hdr_after or has_green_b):
            out_list.append(off + 4)
        off += 4


def locate_orange(reg, found):
    offs = []
    scan_orange_candidates(reg, False, offs)
    for o in offs:
        found.append((o, 8))


def locate_verifiedboot(reg, found):
    needles = ["verifiedbootstate", "verified_boot_state", "vb_state"]
    fn = find_fn_by_string(reg, needles)
    if fn > 0:
        found.append((fn, 7))
        return

    n = reg.length
    best_ldr = 0
    best_fb = 0
    off = 4
    while off + 16 <= n:
        c = dec_cmp_w_imm(rd32(reg, off))
        if c is None or c[1] != 3:
            off += 4
            continue
        rn = c[0]
        c3 = rd32(reg, off + 4)
        if not is_bcond(c3) or (c3 & 0xF) != 0x8:
            off += 4
            continue
        for j in range(3, 9):
            v = rd32(reg, off + j * 4)
            if ((v & 0xFFC00C00) == 0xF8400800 or
                    (v & 0xFFC00C00) == 0xB8800800):
                if off >= 8:
                    ldr_at = 0
                    for k in range(1, 13):
                        a = off - k * 4
                        if a < 0 or a >= n:
                            break
                        lv = rd32(reg, a)
                        d = dec_ldr_w_imm(lv)
                        if d is not None and d[0] == rn:
                            ldr_at = a
                            break
                        d = dec_ldrsw_x_imm(lv)
                        if d is not None and d[0] == rn:
                            ldr_at = a
                            break
                        m = dec_mov_w_imm(lv)
                        if m is not None and m[1] == 0 and m[0] == rn:
                            ldr_at = a
                            break
                    if ldr_at > 0:
                        if best_ldr == 0:
                            best_ldr = ldr_at
                    elif best_fb == 0:
                        best_fb = off - 4
                break
        off += 4
    if best_ldr > 0:
        found.append((best_ldr, 7))
    elif best_fb > 0:
        found.append((best_fb, 7))


def ask_categories():
    out("\n请选择要修补的类别 (多个用逗号如 1,3; 回车=全部):\n")
    out("  [1] 伪装回锁 : 强制使 BootLoader 锁状态显示已锁定\n")
    out("  [2] 去黄字警告 : 去掉 Orange 警告\n")
    out("  [3] 去写保护 : 绕过 UFS 写保护\n")
    for attempt in range(3):
        out("请选择: ", flush=True)
        line = fgets(64)
        if line is None:
            return 15
        s = trim(line)
        if s == "":
            return 15
        m = 0
        bad_digit = False
        for ch in s:
            if ch == "1":
                m |= 1
            elif ch == "2":
                m |= 2
            elif ch == "3":
                m |= 8
            elif "4" <= ch <= "9":
                bad_digit = True
        if m != 0:
            return m
        if attempt < 2:
            out("  无法识别 (只支持 1-3 或其组合, 如 1,2)。%s\n" %
                ("请重新输入:" if bad_digit
                 else "请重新输入:"))
        else:
            out("  多次无法识别, 已按全部处理。\n")
            return 15
    return 15


# ============================================================
# 单文件处理
# ============================================================


def process_file(path, cats, write=True, stats_out=None, out_path=None):
    """处理单个文件; 返回 (rc, ok, already, skip, fail)。

    write      — False 只分析不落盘（GUI 的「分析」按钮用，先看命中点再决定写不写）
    stats_out  — 传入 list 时把命中明细 (name, desc, at, result) 追加进去，
                 省得 GUI 去解析 stdout 的报告文本
    out_path   — 覆盖输出路径；None 用 make_out_name() 的默认命名（同名加 _patched）
    """
    img = read_file(path)
    if img is None:
        out("错误: 无法读取文件: %s\n" % path)
        return 1, 0, 0, 0, 0

    # ---- 自动识别分区 ----
    lk = find_partition(img, "lk")
    bl2 = find_partition(img, "bl2_ext")
    has_lk = lk is not None
    has_bl2 = bl2 is not None
    out("\n[分区识别] %s\n" %
        ("MTK 容器" if has_lk else "裸镜像"))
    if has_lk:
        out("  lk:      偏移 %s  大小 %s\n" % (hex0(lk[0]), hex0(lk[1])))
    if has_bl2:
        out("  bl2_ext: 偏移 %s  大小 %s\n" % (hex0(bl2[0]), hex0(bl2[1])))

    stats = []

    # ---- LK 层语义修补 ----
    if has_lk:
        lk_data = Region(img, lk[0], lk[1])
        lk_base = lk[0]
    else:
        lk_data = Region(img, 0, len(img))
        lk_base = 0
    lk_len = lk_data.length
    hits = []

    # 类别1: 伪装回锁
    if cats & 1:
        # 1) 全局状态读取
        hits.clear()
        locate_global_state(lk_data, hits)
        if not hits:
            note_fail(stats, "全局状态读取",
                      "未找到 adrp;ldr全局;cmp wN,#3;b.hi 结构")
        for h in hits:
            rr = patch_state_zero(lk_data, h[0])
            note_result(stats, "全局状态读取",
                        "ldr 全局;cmp wN,#3;b.hi -> mov wN,#0",
                        lk_base + h[0], rr)

        # 2) 锁定状态检查
        hits.clear()
        locate_lock_state(lk_data, hits)
        if not hits:
            note_fail(stats, "锁定状态检查",
                      "未找到 bl;cmp 或 全局直读;cmp wN,#3;b.hi 结构")
        for h in hits[:2]:
            at = h[0]
            if h[1] == 9:
                rr = patch_state_zero(lk_data, at)
                note_result(stats, "锁定状态检查",
                            "全局状态读/枚举分发 -> mov wN,#0 (强制状态=0)",
                            lk_base + at, rr)
            else:
                rr = PR_ALREADY if rd32(lk_data, at) == MOV_W0_0 else PR_OK
                if rr == PR_OK:
                    wr32(lk_data, at, MOV_W0_0)
                note_result(stats, "锁定状态检查",
                            "bl;cmp w0,#3;b.hi -> mov w0,#0",
                            lk_base + at, rr)
            if rr == PR_OK:
                break

        # 3) verifiedbootstate 分发
        hits.clear()
        locate_verifiedboot(lk_data, hits)
        if not hits:
            note_fail(stats, "引导状态分发",
                      "未找到 verifiedbootstate 引用/跳表")
        for h in hits:
            at = h[0]
            if h[1] == 7 and state_read_reg(rd32(lk_data, at)) >= 0:
                rr = patch_state_zero(lk_data, at)
                note_result(stats, "引导状态分发",
                            "verifiedboot 跳表 -> mov wN,#0 (强制绿色)",
                            lk_base + at, rr)
            elif h[1] == 7 and (rd32(lk_data, at) & 0x7F800000) == 0x52800000:
                note_result(stats, "引导状态分发",
                            "verifiedboot 跳表状态已置 0 (与全局状态读取同点)",
                            lk_base + at, PR_ALREADY)
            else:
                rr = stub_function(lk_data, at)
                note_result(stats, "引导状态分发",
                            "verifiedbootstate 引用函数 -> 强制绿色",
                            lk_base + at, rr)
            break

        # 4) rpmb/状态读取函数打桩 (mod3)
        hits.clear()
        locate_rpmb_read(lk_data, hits)
        if not hits:
            note_result(stats, "rpmb 状态读取", "此固件无该结构 (跳过)",
                        0, PR_SKIP)
        for h in hits:
            rr = stub_function(lk_data, h[0])
            note_result(stats, "rpmb 状态读取",
                        "rpmb/状态读取函数 -> 返回0",
                        lk_base + h[0], rr)
            break

        # 5) csel 条件选择强制 (mod4)
        hits.clear()
        locate_csel_param(lk_data, hits)
        if not hits:
            note_result(stats, "条件选择", "此固件无该结构 (跳过)",
                        0, PR_SKIP)
        for h in hits:
            at = h[0]
            cv = rd32(lk_data, at)
            cs = dec_csel_x_eq(cv)
            if cs is not None:
                rdd, rnn, rmm, sff = cs
                rep = ((0xAA0003E0 if sff else 0x2A0003E0) |
                       (rnn << 16) | rdd)
                rr = PR_ALREADY if cv == rep else PR_OK
                if rr == PR_OK:
                    wr32(lk_data, at, rep)
                note_result(stats, "条件选择",
                            "csel xD,xA,xB,eq -> mov xD,xA (恒取 xA)"
                            if sff else
                            "csel wD,wA,wB,eq -> mov wD,wA (恒取 wA)",
                            lk_base + at, rr)
            elif ((cv & 0xFFE0FFE0) == 0xAA0003E0 or
                  (cv & 0xFFE0FFE0) == 0x2A0003E0):
                note_result(stats, "条件选择", "csel 已强制为 mov (已存在)",
                            lk_base + at, PR_ALREADY)
            else:
                note_fail(stats, "条件选择", "定位点指令异常")
            break

        # 6) 锁定状态写回校验 (mod5/6/8)
        hits.clear()
        locate_state_write(lk_data, hits)
        if not hits:
            note_result(stats, "状态写回校验", "此固件无该结构 (跳过)",
                        0, PR_SKIP)
        for h in hits:
            at = h[0]
            stub4 = (0x52800028, 0xB9000008, MOV_W0_0, RET_INSN)
            if at + 16 > lk_len:
                rr = PR_FAIL
            elif (rd32(lk_data, at) == stub4[0] and
                  rd32(lk_data, at + 4) == stub4[1] and
                  rd32(lk_data, at + 8) == stub4[2] and
                  rd32(lk_data, at + 12) == stub4[3]):
                rr = PR_ALREADY
            else:
                i0 = rd32(lk_data, at)
                if (dec_stp_x29x30_pre(i0) is None and
                        not is_pacia(i0)):
                    rr = PR_FAIL
                else:
                    for k in range(4):
                        wr32(lk_data, at + k * 4, stub4[k])
                    rr = PR_OK
            note_result(stats, "状态写回校验",
                        "锁定状态写回 -> mov w8,#1;str [x0];mov w0,#0;ret",
                        lk_base + at, rr)
            break

    # 类别2: 去黄字
    if cats & 2:
        hits.clear()
        locate_orange(lk_data, hits)
        if not hits:
            done = []
            scan_orange_candidates(lk_data, True, done)
            if done:
                for d in done:
                    note_result(stats, "Orange 警告",
                                "orange 分支已是无条件跳过 (前次已补)",
                                lk_base + d, PR_ALREADY)
            else:
                vb_ok = False
                for st in stats:
                    if st[0] == "引导状态分发" and st[3] != PR_FAIL:
                        vb_ok = True
                if vb_ok:
                    note_result(stats, "Orange 警告",
                                "无 Orange 门 (由引导状态强制绿色覆盖)",
                                0, PR_SKIP)
                else:
                    note_fail(stats, "Orange 警告",
                              "未找到全局状态==2 的黄字门 "
                              "(小米/红米系请连同[1]伪装回锁, 由强制绿色覆盖)")
        for h in hits:
            at = h[0]
            bv = rd32(lk_data, at)
            if not is_bcond(bv):
                note_fail(stats, "Orange 警告", "定位点非条件分支")
                break
            disp = sext((bv >> 5) & 0x7FFFF, 19)
            target = at + (disp << 2)
            repl = 0x14000000 | (((target - at) >> 2) & 0x03FFFFFF)
            rr = PR_ALREADY if rd32(lk_data, at) == repl else PR_OK
            if rr == PR_OK:
                wr32(lk_data, at, repl)
            note_result(stats, "Orange 警告",
                        "orange(2) 分发分支 -> 无条件跳过警告",
                        lk_base + at, rr)

    # 类别4: 读写保护 (UFS-SWP 旁路)
    if cats & 8:
        hits.clear()
        locate_ufs_swp(lk_data, hits)
        if not hits:
            note_fail(stats, "UFS 写保护门控",
                      "未找到 0xc200120 ioctl 门控 / SWP 函数")
        for h in hits:
            at = h[0]
            if h[1] == 8:
                rr = stub_function(lk_data, at)
                note_result(stats, "UFS 写保护门控",
                            "set_write_protect -> 返回0 (旁路写保护)",
                            lk_base + at, rr)
            elif h[1] == 15:
                rep = 0x52800002
                rr = PR_ALREADY if rd32(lk_data, at) == rep else PR_OK
                if rr == PR_OK:
                    wr32(lk_data, at, rep)
                note_result(stats, "UFS 写保护门控",
                            "ioctl 参数 ldr w2 -> mov w2,#0",
                            lk_base + at, rr)
            else:
                rt = 0
                lv = rd32(lk_data, at)
                ld = dec_ldr_w_imm(lv)
                if ld is not None:
                    rt = ld[0]
                else:
                    ls = dec_ldrsw_x_imm(lv)
                    if ls is not None:
                        rt = ls[0]
                    else:
                        mw = dec_mov_w_imm(lv)
                        if mw is not None:
                            rt = mw[0]
                rep = 0x52800020 | rt
                rr = PR_ALREADY if lv == rep else PR_OK
                if rr == PR_OK:
                    wr32(lk_data, at, rep)
                note_result(stats, "UFS 写保护门控",
                            "ldr wN,[sp,#..];cbz -> mov wN,#1",
                            lk_base + at, rr)

    # ---- bl2_ext 层语义修补 (免授权深刷: bl2 安全校验, 无条件自动执行) ----
    if has_bl2:
        bl2_data = Region(img, bl2[0], bl2[1])
        bl2_base = bl2[0]
        hits = []
        locate_bl2_sec(bl2_data, hits)
        if not hits:
            note_result(stats, "bl2 安全校验", "此固件无该结构 (跳过)",
                        0, PR_SKIP)
        for h in hits:
            rr = stub_function(bl2_data, h[0])
            note_result(stats, "bl2 安全校验",
                        "安全校验查询函数 -> 返回0",
                        bl2_base + h[0], rr)
            break
    else:
        note_result(stats, "免授权深刷", "镜像不含 bl2_ext 分区 (跳过)",
                    0, PR_SKIP)

    # ---- 报告 ----
    ok = 0
    already = 0
    skip = 0
    fail = 0
    fails = []
    for st in stats:
        if st[3] == PR_OK:
            ok += 1
        elif st[3] == PR_ALREADY:
            already += 1
        elif st[3] == PR_SKIP:
            skip += 1
        else:
            fail += 1
            fails.append(st[0])
    out("\n==== 修补报告 ====\n")
    for st in stats:
        name, desc, at, result = st
        if result == PR_OK:
            status = "已修补"
        elif result == PR_ALREADY:
            status = "已存在"
        elif result == PR_SKIP:
            status = "跳过"
        else:
            status = "失败"
        out("  [%s] %s @ %s  %s\n" %
            (status, pad16(name), hex0(at), desc))
    out("成功 %d, 已存在 %d, 跳过 %d, 失败 %d\n" %
        (ok, already, skip, fail))
    if fail > 0:
        out("失败点: %s\n" % ", ".join(fails))

    if stats_out is not None:
        stats_out.extend(stats)

    if ok == 0:
        if already > 0:
            out("\n镜像已修补过, 无需重复修补。\n")
        else:
            out("\n未找到可修补的特征 (可能是不支持的镜像)。\n")
        return 1, ok, already, skip, fail

    if not write:
        out("\n[dry-run] 未写出文件（仅分析）。\n")
        return 0, ok, already, skip, fail

    outp = out_path or make_out_name(path)
    if not write_file(outp, img):
        out("\n错误: 无法写入输出文件: %s\n" % outp)
        return 1, ok, already, skip, fail
    out("输出文件: %s\n" % outp)
    return 0, ok, already, skip, fail


# ============================================================
# 批量处理
# ============================================================


def run_batch(paths, cats):
    tok = 0
    talready = 0
    tskip = 0
    tfail = 0
    written = 0
    nowrite = 0
    total = len(paths)
    for i, path in enumerate(paths):
        out("\n==================== [%d/%d] %s ====================\n" %
            (i + 1, total, path))
        rc, ok, already, skip, fail = process_file(path, cats)
        if rc == 0:
            written += 1
        else:
            nowrite += 1
        tok += ok
        talready += already
        tskip += skip
        tfail += fail
    out("\n============================================================\n")
    out(" 批量完成: 文件 %d, 成功 %d, 已存在 %d, 跳过 %d, 失败 %d\n" %
        (total, tok, talready, tskip, tfail))
    out(" 已生成输出 %d 个, 未生成 %d 个\n" % (written, nowrite))
    out("============================================================\n")
    return 0 if tfail == 0 else 1


# ============================================================
# 入口
# ============================================================


def entry_point(paths):
    init_console()
    out("============================================================\n")
    out(" 通用伪回锁 + 免授权深刷修补工具\n")
    out(" 不依赖具体固件: 按 AArch64 指令语义自动定位修补点\n")
    out(" 用法: 把镜像文件拖到本程序上可批量修补, 或直接输入路径\n")
    out("============================================================\n")

    for i in range(len(paths)):
        p = paths[i]
        if len(p) >= 2 and p[0] == '"' and p[-1] == '"':
            paths[i] = p[1:-1]

    if not paths:
        out("请输入文件路径: ", flush=True)
        line = fgets(4096)
        if line is None:
            press_enter()
            return 1
        path = trim(line)
        if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
            path = path[1:-1]
        if path == "":
            out("错误: 未输入文件路径\n")
            press_enter()
            return 1
        paths.append(path)
    else:
        out("批量模式: %d 个文件\n" % len(paths))
        for i, p in enumerate(paths):
            out("  [%d] %s\n" % (i + 1, p))

    cats = ask_categories()
    out("已选类别: %s%s%s\n" %
        ("伪装回锁 " if cats & 1 else "",
         "去黄字 " if cats & 2 else "",
         "去写保护" if cats & 8 else ""))
    out("bl2 安全校验: 自动执行\n")
    rc = run_batch(paths, cats)
    press_enter()
    return rc


if __name__ == "__main__":
    sys.exit(entry_point(list(sys.argv[1:])))
