# -*- coding: utf-8 -*-
"""vendored payload_dumper 的回归测试（最小 payload / zip，不依赖真实固件）。"""
import hashlib
import http.server
import socketserver
import struct
import threading
import time
import zipfile

import pytest

from payload_dumper import future_util, mtio
from payload_dumper import update_metadata_pb2 as um
from payload_dumper.dumper import Dumper
from payload_dumper.ziputil import get_zip_stored_entry_offset


def _manifest(block_size=4096):
    m = um.DeltaArchiveManifest()
    m.block_size = block_size
    return m


def _partition(m, name="system"):
    p = m.partitions.add()
    p.partition_name = name
    return p


def _op(partition, op_type, start=0, blocks=1, data_offset=0,
        data_length=0):
    op = partition.operations.add()
    op.type = op_type
    op.data_offset = data_offset
    op.data_length = data_length
    ext = op.dst_extents.add()
    ext.start_block = start
    ext.num_blocks = blocks
    return op


def _payload(manifest, data=b"", manifest_size=None,
             signature_size=0):
    body = manifest.SerializeToString()
    size = len(body) if manifest_size is None else manifest_size
    header = (b"CrAU" + struct.pack(">Q", 2) + struct.pack(">Q", size)
              + struct.pack(">I", signature_size))
    return header + body + data


def _open_dumper(tmp_path, payload, **kwargs):
    path = tmp_path / "payload.bin"
    path.write_bytes(payload)
    f = mtio.MTFile(str(path), "r")
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    kwargs.setdefault("progress_cb", lambda *a: None)
    try:
        return Dumper(f, out=str(out), **kwargs), f
    except Exception:
        f.close()
        raise


def test_truncated_manifest_rejected(tmp_path):
    m = _manifest()
    _partition(m)
    body = m.SerializeToString()
    payload = _payload(m, manifest_size=len(body) + 100)
    with pytest.raises(ValueError, match="manifest"):
        d, f = _open_dumper(tmp_path, payload)
        f.close()


def test_empty_manifest_rejected(tmp_path):
    m = _manifest()
    _partition(m)
    payload = _payload(m, manifest_size=0)
    with pytest.raises(ValueError, match="manifest"):
        d, f = _open_dumper(tmp_path, payload)
        f.close()


def test_invalid_block_size_rejected(tmp_path):
    m = _manifest(block_size=0)
    _partition(m)
    with pytest.raises(ValueError, match="block size"):
        d, f = _open_dumper(tmp_path, _payload(m))
        f.close()


def test_payload_without_partitions_rejected(tmp_path):
    with pytest.raises(ValueError, match="no partitions"):
        d, f = _open_dumper(tmp_path, _payload(_manifest()))
        f.close()


def test_truncated_xz_rejected(tmp_path):
    import lzma
    raw = b"A" * 4096
    comp = lzma.compress(raw)
    m = _manifest()
    p = _partition(m)
    _op(p, um.InstallOperation.REPLACE_XZ, data_length=len(comp) - 1)
    payload = _payload(m, comp[:-1])
    d, f = _open_dumper(tmp_path, payload, images="system", workers=1,
                        progress_cb=lambda *a: None)
    with pytest.raises(ValueError, match="REPLACE_XZ"):
        d.run()
    assert f.closed() is True
    assert not (tmp_path / "out" / "system.img").exists()


def test_missing_requested_partition_rejected(tmp_path):
    m = _manifest()
    _partition(m, "system")
    d, f = _open_dumper(tmp_path, _payload(m), images="vendor", workers=1,
                        progress_cb=lambda *a: None)
    with pytest.raises(ValueError, match="not found"):
        d.run()


def test_zip64_extra_with_normal_eocd(tmp_path):
    name = b"payload.bin"
    data = b"X" * 100
    extra = struct.pack("<HHQQ", 1, 16, 100, 100)
    lh = (struct.pack("<IHHHHHIIIHH", 0x04034B50, 45, 0, 0, 0, 0, 0,
                      0xFFFFFFFF, 0xFFFFFFFF, len(name), len(extra))
          + name + extra)
    cextra = struct.pack("<HHQQ", 1, 16, 100, 100)
    cd = (struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 45, 45, 0, 0, 0, 0,
                      0, 0xFFFFFFFF, 0xFFFFFFFF, len(name), len(cextra),
                      0, 0, 0, 0, 0)
          + name + cextra)
    eocd = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 1, 1,
                       len(cd), len(lh) + len(data), 0)
    path = tmp_path / "ota.zip"
    path.write_bytes(lh + data + cd + eocd)
    f = mtio.MTFile(str(path), "r")
    try:
        off, size = get_zip_stored_entry_offset(f, "payload.bin")
        assert off == len(lh)
        assert size == 100
    finally:
        f.close()


def test_zip64_local_header_offset(tmp_path):
    name = b"payload.bin"
    data = b"X" * 100
    extra = struct.pack("<HHQQ", 1, 16, 100, 100)
    lh = (struct.pack("<IHHHHHIIIHH", 0x04034B50, 45, 0, 0, 0, 0, 0,
                      0xFFFFFFFF, 0xFFFFFFFF, len(name), len(extra))
          + name + extra)
    cextra = struct.pack("<HHQQQ", 1, 24, 100, 100, 0)
    cd = (struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 45, 45, 0, 0, 0, 0,
                      0, 0xFFFFFFFF, 0xFFFFFFFF, len(name), len(cextra),
                      0, 0, 0, 0, 0xFFFFFFFF)
          + name + cextra)
    eocd = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 1, 1,
                       len(cd), len(lh) + len(data), 0)
    path = tmp_path / "ota.zip"
    path.write_bytes(lh + data + cd + eocd)
    f = mtio.MTFile(str(path), "r")
    try:
        off, size = get_zip_stored_entry_offset(f, "payload.bin")
        assert off == len(lh)
        assert size == 100
    finally:
        f.close()


def test_compressed_payload_error_not_masked(tmp_path):
    path = tmp_path / "ota.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("payload.bin", b"CrAU" + b"\x00" * 20)
    f = mtio.MTFile(str(path), "r")
    try:
        with pytest.raises(ValueError, match="target not stored"):
            Dumper(f, out=str(tmp_path), progress_cb=lambda *a: None)
    finally:
        f.close()


def test_mtio_closed_method(tmp_path):
    path = tmp_path / "x.bin"
    path.write_bytes(b"abc")
    f = mtio.MTFile(str(path), "r")
    assert f.closed() is False
    f.close()
    assert f.closed() is True


def test_wait_interruptible_empty():
    assert future_util.wait_interruptible([]) == (set(), set())


def test_dumper_without_progress_callback(tmp_path):
    m = _manifest()
    p = _partition(m)
    _op(p, um.InstallOperation.ZERO)
    d, f = _open_dumper(tmp_path, _payload(m), images="system", workers=1,
                        progress_cb=None)
    d.run()
    assert (tmp_path / "out" / "system.img").exists()


def test_failure_keeps_existing_output(tmp_path):
    m = _manifest()
    p = _partition(m)
    _op(p, 7)  # DISCARD, unsupported
    out = tmp_path / "out"
    out.mkdir()
    (out / "system.img").write_bytes(b"OLD")
    d, f = _open_dumper(tmp_path, _payload(m), images="system", workers=1,
                        progress_cb=lambda *a: None)
    with pytest.raises(ValueError, match="Unsupported"):
        d.run()
    assert f.closed() is True
    assert (out / "system.img").read_bytes() == b"OLD"
    assert not list(out.glob("system.img.tmp.*"))


def test_cancel_keeps_existing_output(tmp_path):
    m = _manifest()
    p = _partition(m)
    _op(p, um.InstallOperation.ZERO, start=0)
    _op(p, um.InstallOperation.ZERO, start=1)
    out = tmp_path / "out"
    out.mkdir()
    (out / "system.img").write_bytes(b"OLD")
    d, f = _open_dumper(tmp_path, _payload(m), images="system", workers=1,
                        progress_cb=lambda *a: None)

    def fake(operation, out_file, old_file):
        d.cancel()

    d.data_for_op = fake
    d.run()
    assert (out / "system.img").read_bytes() == b"OLD"
    assert not list(out.glob("system.img.tmp.*"))


def test_concurrent_failure_waits_for_running_ops(tmp_path):
    m = _manifest()
    p = _partition(m)
    _op(p, um.InstallOperation.ZERO, start=0)
    _op(p, um.InstallOperation.ZERO, start=1)
    d, f = _open_dumper(tmp_path, _payload(m), images="system", workers=2,
                        progress_cb=lambda *a: None)
    completed = []
    errors = []

    def fake(operation, out_file, old_file):
        idx = operation["operation"].dst_extents[0].start_block
        if idx == 0:
            time.sleep(0.1)
            raise ValueError("first op failed")
        time.sleep(0.3)
        try:
            out_file.write(0, b"x")
            completed.append(True)
        except Exception as exc:
            errors.append(exc)

    d.data_for_op = fake
    with pytest.raises(ValueError, match="first op failed"):
        d.run()
    assert completed and not errors


def test_partition_hash_verified(tmp_path):
    raw = b"B" * 4096
    m = _manifest()
    p = _partition(m)
    _op(p, um.InstallOperation.REPLACE, data_length=len(raw))
    p.new_partition_info.size = len(raw)
    p.new_partition_info.hash = hashlib.sha256(raw).digest()
    d, f = _open_dumper(tmp_path, _payload(m, raw), images="system",
                        workers=1, progress_cb=lambda *a: None)
    d.run()
    assert (tmp_path / "out" / "system.img").read_bytes() == raw


def test_partition_hash_mismatch_rejected(tmp_path):
    raw = b"B" * 4096
    m = _manifest()
    p = _partition(m)
    _op(p, um.InstallOperation.REPLACE, data_length=len(raw))
    p.new_partition_info.size = len(raw)
    p.new_partition_info.hash = b"0" * 32
    d, f = _open_dumper(tmp_path, _payload(m, raw), images="system",
                        workers=1, progress_cb=lambda *a: None)
    with pytest.raises(ValueError, match="partition hash"):
        d.run()
    assert not (tmp_path / "out" / "system.img").exists()


def test_source_hash_verified(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    (old / "system.img").write_bytes(b"O" * 4096)
    m = _manifest()
    p = _partition(m)
    op = _op(p, um.InstallOperation.SOURCE_COPY, data_length=0)
    src = op.src_extents.add()
    src.start_block = 0
    src.num_blocks = 1
    op.src_sha256_hash = b"0" * 32
    d, f = _open_dumper(tmp_path, _payload(m), images="system", workers=1,
                        diff=True, old=str(old), progress_cb=lambda *a: None)
    with pytest.raises(ValueError, match="source data hash"):
        d.run()


def test_http_range_reader_returns_bytes():
    from payload_dumper.http_file import HttpRangeFileMTIO

    data = bytes(range(256)) * 4

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()

        def do_GET(self):
            rng = self.headers.get("Range", "bytes=0-0")
            start_s, end_s = rng.split("=", 1)[1].split("-", 1)
            start = int(start_s)
            end = int(end_s) if end_s else len(data) - 1
            end = min(end, len(data) - 1)
            body = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range",
                             f"bytes {start}-{end}/{len(data)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/x"
    f = HttpRangeFileMTIO(url)
    try:
        assert f.client.headers.get("Accept-Encoding") == "identity"
        assert f.get_size() == len(data)
        chunk = f.read(10, 5)
        assert isinstance(chunk, bytes)
        assert chunk == data[10:15]
    finally:
        f.close()
        server.shutdown()
        server.server_close()
