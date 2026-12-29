# -*- coding: utf-8 -*-
"""ui.payload 的纯逻辑测试：分区名安全校验与请求头解析。"""
import pytest

from ui import payload as pl


@pytest.mark.parametrize("name", ["system", "vendor_a", "my_preload", "a.b-c_d"])
def test_safe_partition_name_accepts_normal(name):
    assert pl.is_safe_partition_name(name)


@pytest.mark.parametrize("name", ["", ".", "..", "../x", "a/b", "a\\b", "a b", None])
def test_safe_partition_name_rejects_bad(name):
    assert not pl.is_safe_partition_name(name)


@pytest.mark.parametrize("name", ["con", "NUL.txt", "system.", "aux"])
def test_safe_partition_name_rejects_windows_reserved(name):
    assert not pl.is_safe_partition_name(name)


def test_validate_partition_names_raises_on_traversal():
    with pytest.raises(pl.PayloadError, match="非法分区名"):
        pl.validate_partition_names(["system", "../../.ssh/authorized_keys"])


def test_parse_headers():
    assert pl.parse_headers("Authorization: Bearer x\n\nUser-Agent: test") == {
        "Authorization": "Bearer x",
        "User-Agent": "test",
    }


# ---------------- payload_dumper：多 extent 写入与分块写零 ----------------
# 一个 InstallOperation 可以覆盖多个 dst_extent；旧实现只写 dst_extents[0]，
# 多 extent 的镜像会静默丢数据。这里直接测写入辅助函数（不需要 payload 文件）。

class _Ext(object):
    def __init__(self, start, n):
        self.start_block = start
        self.num_blocks = n


class _Out(object):
    def __init__(self):
        self.writes = []

    def write(self, off, data):
        self.writes.append((off, len(data)))


def _dumper(block_size=512):
    from payload_dumper.dumper import Dumper
    d = object.__new__(Dumper)
    d.block_size = block_size
    return d


def test_write_extents_writes_each_extent():
    d = _dumper()
    out = _Out()
    d._write_extents(out, [_Ext(0, 1), _Ext(10, 2)],
                     b"a" * 512 + b"b" * 1024)
    assert out.writes == [(0, 512), (10 * 512, 1024)]


def test_write_extents_rejects_short_data():
    d = _dumper()
    with pytest.raises(ValueError, match="shorter"):
        d._write_extents(_Out(), [_Ext(0, 2)], b"a" * 512)


def test_write_extents_rejects_extra_data():
    d = _dumper()
    with pytest.raises(ValueError, match="longer"):
        d._write_extents(_Out(), [_Ext(0, 1)], b"a" * 1024)


def test_write_zeros_is_chunked():
    d = _dumper()
    out = _Out()
    d._write_zeros(out, 0, 3 * 1024 * 1024)
    assert sum(n for _o, n in out.writes) == 3 * 1024 * 1024
    assert len(out.writes) >= 3
