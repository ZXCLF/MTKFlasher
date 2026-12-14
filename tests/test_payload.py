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


def test_validate_partition_names_raises_on_traversal():
    with pytest.raises(pl.PayloadError, match="非法分区名"):
        pl.validate_partition_names(["system", "../../.ssh/authorized_keys"])


def test_parse_headers():
    assert pl.parse_headers("Authorization: Bearer x\n\nUser-Agent: test") == {
        "Authorization": "Bearer x",
        "User-Agent": "test",
    }
