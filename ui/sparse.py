# -*- coding: utf-8 -*-
"""Android sparse 镜像展开为 raw（纯 Python，流式处理）。

scatter 固件包里的 system/vendor/odm 常是 sparse 格式，直接刷进分区写进去的
是稀疏元数据而不是真实数据，必须先展开。单块与总大小都设上限，防止畸形镜像
把磁盘写爆；所有数据按 1MB 块读写，不把整个 chunk 一次放进内存。
"""
import struct

MAGIC = 0xED26FF3A
MAX_OUTPUT = 64 * 1024 ** 3
CHUNK_RAW = 0xCAC1
CHUNK_FILL = 0xCAC2
CHUNK_DONT_CARE = 0xCAC3
CHUNK_CRC32 = 0xCAC4

_HEADER_FMT = "<IHHHHIIII"
_HEADER_SIZE = 28
_CHUNK_FMT = "<HHII"
_CHUNK_HEADER_SIZE = 12
_MAX_BLOCK_SIZE = 16 * 1024 * 1024
_IO_CHUNK = 1024 * 1024


class SparseError(Exception):
    pass


def is_sparse(path):
    """文件开头 4 字节为 sparse 魔数即判定为 sparse 镜像。"""
    try:
        with open(path, "rb") as fp:
            head = fp.read(4)
        return len(head) == 4 and struct.unpack("<I", head)[0] == MAGIC
    except Exception:
        return False


def _stream_copy(source, target, length):
    """从 source 流式复制 length 字节到 target。"""
    remaining = length
    while remaining:
        piece = source.read(min(remaining, _IO_CHUNK))
        if not piece:
            raise SparseError("sparse RAW 数据截断")
        target.write(piece)
        remaining -= len(piece)


def _emit_repeat(target, unit, length):
    """把 unit 重复写满 length 字节，按 1MB 块输出，不一次性分配。"""
    if length <= 0 or not unit:
        return
    block = (unit * (_IO_CHUNK // len(unit) + 1))[:_IO_CHUNK]
    while length:
        n = min(length, len(block))
        target.write(block[:n])
        length -= n


def _expand_fill(source, target, payload, block_size, chunk_size):
    """处理 FILL chunk：读取 4 字节填充值并铺满整个 chunk。"""
    if payload < 4:
        raise SparseError("sparse FILL 长度异常")
    pattern = source.read(4)
    if len(pattern) != 4:
        raise SparseError("sparse FILL 数据截断")
    if payload > 4:
        source.seek(payload - 4, 1)
    if block_size % 4:
        raise SparseError("sparse FILL block 不是 4 的倍数")
    _emit_repeat(target, pattern, chunk_size)


def expand(src, dst):
    """把 sparse 镜像 src 展开成 raw 镜像 dst，返回 dst。"""
    with open(src, "rb") as fin:
        head = fin.read(_HEADER_SIZE)
        if len(head) != _HEADER_SIZE:
            raise SparseError("sparse 头截断")
        (magic, _major, _minor, _fhsz, chunk_hdr_size, block_size,
         total_blocks, chunk_count, _checksum) = struct.unpack(_HEADER_FMT, head)
        if magic != MAGIC:
            raise SparseError("不是 Android sparse 镜像")
        if not 0 < block_size <= _MAX_BLOCK_SIZE:
            raise SparseError("sparse block size 异常")
        if chunk_hdr_size not in (0, _CHUNK_HEADER_SIZE):
            raise SparseError("sparse chunk 头大小异常")

        produced = 0
        with open(dst, "wb") as fout:
            for _ in range(chunk_count):
                chunk_head = fin.read(_CHUNK_HEADER_SIZE)
                if len(chunk_head) != _CHUNK_HEADER_SIZE:
                    raise SparseError("sparse chunk 截断")
                (chunk_type, _reserved, block_count,
                 total_len) = struct.unpack(_CHUNK_FMT, chunk_head)
                chunk_size = block_count * block_size
                if chunk_size > MAX_OUTPUT:
                    raise SparseError("sparse 单块过大")
                if produced + chunk_size > MAX_OUTPUT:
                    raise SparseError("sparse 展开超过 64 GB 限制")
                payload = max(0, int(total_len) - _CHUNK_HEADER_SIZE)

                if chunk_type == CHUNK_RAW:
                    if payload != chunk_size:
                        raise SparseError("sparse RAW 长度异常")
                    _stream_copy(fin, fout, payload)
                elif chunk_type == CHUNK_FILL:
                    _expand_fill(fin, fout, payload, block_size, chunk_size)
                elif chunk_type == CHUNK_DONT_CARE:
                    if payload:
                        fin.seek(payload, 1)
                    _emit_repeat(fout, b"\x00", chunk_size)
                elif chunk_type == CHUNK_CRC32:
                    if payload:
                        fin.seek(payload, 1)
                else:
                    raise SparseError("未知 sparse chunk：0x%x" % chunk_type)
                produced += chunk_size

        if total_blocks and produced != total_blocks * block_size:
            raise SparseError("sparse 总块数不一致")
    return dst
