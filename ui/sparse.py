# -*- coding: utf-8 -*-
"""Android sparse 镜像展开（纯 Python，零外部二进制）。

用途：scatter 固件包里 system/vendor/odm 等镜像是 sparse 格式，刷写前
必须展开成 raw，否则写进分区的是稀疏元数据而非真实数据。

安全限制：单块/总量上限（64 GB），防止畸形 sparse 把磁盘写爆。
"""
import struct

MAGIC = 0xED26FF3A
MAX_OUTPUT = 64 * 1024 ** 3
_IO_BLOCK = 1024 * 1024      # 单次读写上限：畸形镜像的单个 chunk 不再整块进内存
CHUNK_RAW = 0xCAC1
CHUNK_FILL = 0xCAC2
CHUNK_DONT_CARE = 0xCAC3
CHUNK_CRC32 = 0xCAC4


class SparseError(Exception):
    pass


def is_sparse(path):
    """判断文件是否 Android sparse 镜像（魔数 0xED26FF3A）。"""
    try:
        with open(path, "rb") as f:
            return struct.unpack("<I", f.read(4))[0] == MAGIC
    except Exception:
        return False


def _write_pattern(out, pattern, total):
    """把 pattern 重复写满 total 字节，按 1MB 块输出（不一次性分配）。"""
    if total <= 0 or not pattern:
        return
    block = pattern * (_IO_BLOCK // len(pattern) + 1)
    block = block[:_IO_BLOCK]
    remain = total
    while remain > 0:
        n = min(remain, len(block))
        out.write(block if n == len(block) else block[:n])
        remain -= n


def _copy_bytes(src, out, total):
    """从 src 流式拷贝 total 字节到 out，按 1MB 块读取。"""
    remain = total
    while remain > 0:
        piece = src.read(min(remain, _IO_BLOCK))
        if not piece:
            raise SparseError("sparse RAW 数据截断")
        out.write(piece)
        remain -= len(piece)


def expand(src, dst):
    """把 sparse 镜像 src 展开成 raw 镜像 dst，返回 dst。

    dst 通常放到临时目录，用完即删（多个 GB 级 sparse 串行展开、不并发放大峰值）。
    所有 chunk 都按块流式写，避免畸形/超大镜像一次性申请几十 GB 内存。
    """
    with open(src, "rb") as f:
        hdr = f.read(28)
        if len(hdr) != 28:
            raise SparseError("sparse 头截断")
        magic, major, minor, fhsz, chsz, blk, total_blks, total_chunks, checksum = \
            struct.unpack("<IHHHHIIII", hdr)
        if magic != MAGIC:
            raise SparseError("不是 Android sparse 镜像")
        if blk <= 0 or blk > 16 * 1024 * 1024:
            raise SparseError("sparse block size 异常")
        if chsz not in (0, 12):
            raise SparseError("sparse chunk 头大小异常")
        written = 0
        with open(dst, "wb") as out:
            for _ in range(total_chunks):
                hdr = f.read(12)
                if len(hdr) != 12:
                    raise SparseError("sparse chunk 截断")
                ctype, _res, cblocks, total = struct.unpack("<HHII", hdr)
                size = cblocks * blk
                if size > MAX_OUTPUT:
                    raise SparseError("sparse 单块过大")
                if written + size > MAX_OUTPUT:
                    raise SparseError("sparse 展开超过 64 GB 限制")
                data_len = max(0, int(total) - 12)
                if ctype == CHUNK_RAW:
                    if data_len != size:
                        raise SparseError("sparse RAW 长度异常")
                    _copy_bytes(f, out, data_len)
                elif ctype == CHUNK_FILL:
                    if data_len < 4:
                        raise SparseError("sparse FILL 长度异常")
                    pattern = f.read(4)
                    if len(pattern) != 4:
                        raise SparseError("sparse FILL 数据截断")
                    if data_len > 4:
                        f.seek(data_len - 4, 1)
                    if blk % 4:
                        raise SparseError("sparse FILL block 不是 4 的倍数")
                    _write_pattern(out, pattern, size)
                elif ctype == CHUNK_DONT_CARE:
                    if data_len:
                        f.seek(data_len, 1)
                    _write_pattern(out, b"\x00", size)
                elif ctype == CHUNK_CRC32:
                    if data_len:
                        f.seek(data_len, 1)
                else:
                    raise SparseError("未知 sparse chunk：0x%x" % ctype)
                written += size
        if total_blks and written != total_blks * blk:
            raise SparseError("sparse 总块数不一致")
    return dst
