# -*- coding: utf-8 -*-
"""oplus_super_packer 的纯函数测试（不调用 lpmake / simg2img）。"""
import importlib.util
import struct
from pathlib import Path

import pytest

PACKER_PATH = (Path(__file__).resolve().parents[1]
               / "oplus_super_packer" / "oplus_super_packer.py")


@pytest.fixture(scope="module")
def packer():
    spec = importlib.util.spec_from_file_location(
        "oplus_super_packer_under_test", PACKER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sparse_image(path, chunks, blk_size=4096):
    """chunks: [(type, blocks, payload_bytes)]，payload 已按格式准备好。"""
    total_blocks = sum(blocks for _type, blocks, _payload in chunks)
    header = struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12,
                         blk_size, total_blocks, len(chunks), 0)
    body = bytearray()
    for chunk_type, blocks, payload in chunks:
        body += struct.pack("<HHII", chunk_type, 0, blocks,
                            12 + len(payload))
        body += payload
    path.write_bytes(header + bytes(body))


def test_align_up(packer):
    assert packer.align_up(0, 4096) == 0
    assert packer.align_up(1, 4096) == 4096
    assert packer.align_up(4096, 4096) == 4096
    assert packer.align_up(4097, 4096) == 8192
    # 非 2 的幂的对齐值也要正确
    assert packer.align_up(10, 3) == 12


def test_is_sparse_image(packer, tmp_path):
    sparse = tmp_path / "a.sparse"
    _sparse_image(sparse, [(0xCAC3, 1, b"")])
    assert packer.is_sparse_image(str(sparse))
    raw = tmp_path / "a.img"
    raw.write_bytes(b"not sparse")
    assert not packer.is_sparse_image(str(raw))


def test_read_sparse_range_crosses_chunks(packer, tmp_path):
    sparse = tmp_path / "a.sparse"
    _sparse_image(sparse, [
        (0xCAC3, 1, b""),                       # 4096 个 0
        (0xCAC1, 1, b"\xAB" * 4096),            # RAW
        (0xCAC2, 1, b"\xCD" * 4),               # FILL 0xCD
    ])
    assert packer.read_sparse_range(str(sparse), 0, 4096) == b"\x00" * 4096
    assert packer.read_sparse_range(str(sparse), 4096, 4096) == b"\xAB" * 4096
    assert packer.read_sparse_range(str(sparse), 8192, 4096) == b"\xCD" * 4096
    assert (packer.read_sparse_range(str(sparse), 4090, 12)
            == b"\x00" * 6 + b"\xAB" * 6)
    assert packer.read_sparse_range(str(sparse), 0, 3 * 4096) == (
        b"\x00" * 4096 + b"\xAB" * 4096 + b"\xCD" * 4096)


def test_read_sparse_range_rejects_unknown_chunk(packer, tmp_path):
    sparse = tmp_path / "a.sparse"
    _sparse_image(sparse, [(0xCAC5, 1, b"")])
    with pytest.raises(ValueError):
        packer.read_sparse_range(str(sparse), 0, 16)


def test_resolve_super_meta_pointer(packer, tmp_path):
    real = tmp_path / "super_meta.10010111.raw"
    real.write_bytes(b"x" * 5000)
    pointer = tmp_path / "super_meta.raw"
    pointer.write_text("super_meta.10010111.raw", encoding="utf-8")
    assert packer.resolve_super_meta(str(tmp_path), "super_meta.raw") == str(real)
    assert packer.resolve_super_meta(str(tmp_path), "super_meta.10010111.raw") == str(real)


def test_verify_super_meta_raw_and_sparse(packer, tmp_path):
    meta = b"X" * 100
    meta_path = tmp_path / "super_meta.raw"
    meta_path.write_bytes(meta)

    raw = tmp_path / "raw.img"
    raw.write_bytes(b"\x00" * 8192 + meta)
    packer.verify_super_meta(str(meta_path), str(raw))

    sparse = tmp_path / "sparse.img"
    _sparse_image(sparse, [
        (0xCAC3, 2, b""),
        (0xCAC1, 1, meta + b"\x00" * (4096 - len(meta))),
    ])
    packer.verify_super_meta(str(meta_path), str(sparse))

    bad = tmp_path / "bad.raw"
    bad.write_bytes(b"\x00" * 8192 + b"Y" * 100)
    with pytest.raises(SystemExit):
        packer.verify_super_meta(str(meta_path), str(bad))
