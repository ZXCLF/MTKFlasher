#!/usr/bin/env python
import bz2
import io
import json
import lzma
import os
import re
import struct
import sys
from zstd import ZSTD_uncompress
from concurrent.futures import ThreadPoolExecutor
from concurrent import futures
from multiprocessing import cpu_count
import signal
import threading

import bsdiff4.core

import hashlib
import brotli

from . import mtio
from . import update_metadata_pb2 as um
from .update_metadata_pb2 import InstallOperation
from .ziputil import get_zip_stored_entry_offset
from .future_util import wait_interruptible


_RE_PART_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_RE_WIN_RESERVED = re.compile(
    r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.IGNORECASE)
MAX_MANIFEST_SIZE = 64 * 1024 * 1024
MAX_SIGNATURE_SIZE = 16 * 1024 * 1024


def _safe_partition_name(name):
    name = str(name or "")
    if (name in (".", "..") or name.endswith((".", " "))
            or _RE_WIN_RESERVED.match(name)
            or _RE_PART_NAME.fullmatch(name) is None):
        raise ValueError("unsafe partition name: %r" % name)
    return name


def u32(x):
    return struct.unpack(">I", x)[0]


def u64(x):
    return struct.unpack(">Q", x)[0]

BSDF2_MAGIC = b'BSDF2'
_ZERO_BLOCK = b"\x00" * (1024 * 1024)

def bsdf2_decompress(alg, data):
    if alg == 0:
        return data
    elif alg == 1:
        dec = bz2.BZ2Decompressor()
        out = dec.decompress(data)
        if not dec.eof or dec.unused_data:
            raise ValueError("bsdiff bzip2 data truncated or has trailing data")
        return out
    elif alg == 2:
        dec = brotli.Decompressor()
        out = dec.process(data)
        if not dec.is_finished():
            raise ValueError("bsdiff brotli data truncated")
        return out
    else:
        raise ValueError(f'unknown algorithm {alg}')


# Adapted from bsdiff4.read_patch
def bsdf2_read_patch(fi):
    """read a bsdiff/BSDF2-format patch from stream 'fi'
    """
    magic = fi.read(8)
    if magic == bsdiff4.format.MAGIC:
        # bsdiff4 uses bzip2 (algorithm 1)
        alg_control = alg_diff = alg_extra = 1
    elif magic[:5] == BSDF2_MAGIC:
        alg_control = magic[5]
        alg_diff = magic[6]
        alg_extra = magic[7]
    else:
        raise ValueError("incorrect magic bsdiff/BSDF2 header")

    # length headers
    len_control = bsdiff4.core.decode_int64(fi.read(8))
    len_diff = bsdiff4.core.decode_int64(fi.read(8))
    len_dst = bsdiff4.core.decode_int64(fi.read(8))
    if len_control < 0 or len_diff < 0 or len_dst < 0:
        raise ValueError("invalid bsdiff header lengths")

    # read the control header
    bcontrol = bsdf2_decompress(alg_control, fi.read(len_control))
    if len(bcontrol) % 24:
        raise ValueError("invalid bsdiff control block length")
    tcontrol = [(bsdiff4.core.decode_int64(bcontrol[i:i + 8]),
                 bsdiff4.core.decode_int64(bcontrol[i + 8:i + 16]),
                 bsdiff4.core.decode_int64(bcontrol[i + 16:i + 24]))
                for i in range(0, len(bcontrol), 24)]

    # read the diff and extra blocks
    bdiff = bsdf2_decompress(alg_diff, fi.read(len_diff))
    bextra = bsdf2_decompress(alg_extra, fi.read())
    return len_dst, tcontrol, bdiff, bextra


class Dumper:
    def __init__(
        self, payloadfile, out, diff=None, old=None, images="", workers=cpu_count(), list_partitions=False, extract_metadata=False, output_files = True, progress_cb=None
    ):
        self.payloadfile: mtio.MTIOBase = payloadfile
        # 进度回调：progress_cb(done_ops, total_ops, partition_name)。
        # 提供时走回调（GUI 进程内调用、真进度条），不再初始化 enlighten 终端进度条；
        # 不提供时保持原 enlighten 行为（CLI 用）。
        self.progress_cb = progress_cb
        self._done_ops = 0
        self._total_ops = 0
        self._op_lock = threading.Lock()
        if progress_cb is None:
            try:
                from enlighten import get_manager  # 惰性导入：仅 CLI 终端进度条需要
                self.manager = get_manager()
            except ImportError:
                self.manager = None
        else:
            self.manager = None
        self.out = out
        self.diff = diff
        self.old = old
        self.images = images
        self.workers = max(1, int(workers or 1))
        self.list_partitions = list_partitions
        self.extract_metadata = extract_metadata
        self.output_files = output_files
        # 协作式取消：进程内调用（GUI）无法用 KeyboardInterrupt/sys.exit 中止，
        # 用这个标志让 do_op / 分区循环尽早退出。CLI 路径不受影响。
        self._cancel = False

        if self.extract_metadata:
            self.extract_and_display_metadata()
        else:
            head = self.payloadfile.read(0, 4)
            if head == b"CrAU":
                self.base_off = 0
                self.payload_size = self.payloadfile.get_size()
            else:
                try:
                    off, size = get_zip_stored_entry_offset(
                        self.payloadfile, 'payload.bin')
                    self.base_off = off
                    self.payload_size = size
                except ValueError as exc:
                    msg = str(exc)
                    if "not a zip" in msg or "not enough length" in msg:
                        self.base_off = 0
                        self.payload_size = self.payloadfile.get_size()
                    else:
                        raise

            self.parse_metadata()

            if self.list_partitions:
                self.list_partitions_info()

    def cancel(self):
        """请求中止解包（线程安全）。已提交的 op 会在下一个检查点抛 CancelledError。"""
        self._cancel = True

    def run(self):
        try:
            if self.list_partitions or self.extract_metadata:
                return

            if not str(self.images).strip():
                partitions = self.dam.partitions
            else:
                partitions = []
                missing = []
                for image in str(self.images).split(","):
                    image = image.strip()
                    if not image:
                        continue
                    found = False
                    for dam_part in self.dam.partitions:
                        if dam_part.partition_name == image:
                            partitions.append(dam_part)
                            found = True
                            break
                    if not found:
                        missing.append(image)
                if missing:
                    raise ValueError(
                        "partition(s) not found in payload: %s"
                        % ", ".join(missing))

            if len(partitions) == 0:
                print("Not operating on any partitions")
                return 0

            partitions_with_ops = []
            for partition in partitions:
                operations = []
                for operation in partition.operations:
                    operations.append(
                        {
                            "operation": operation,
                            "offset": self.data_offset + operation.data_offset,
                            "length": operation.data_length,
                        }
                    )
                partitions_with_ops.append(
                    {
                        "partition": partition,
                        "operations": operations,
                    }
                )

            self._total_ops = sum(len(p["operations"])
                                  for p in partitions_with_ops)
            self._done_ops = 0
            self.multiprocess_partitions(partitions_with_ops)
            # make progressbar not overlaid by shell prompt
            print()
        finally:
            try:
                if self.manager is not None:
                    self.manager.stop()
            finally:
                try:
                    self.payloadfile.close()
                except Exception:
                    pass

    def multiprocess_partitions(self, partitions):
        with ThreadPoolExecutor(max_workers=self.workers) as executor:
            for part in partitions:
                if self._cancel:
                    break
                bar = None
                try:
                    partition_name = part["partition"].partition_name
                    # 回调模式（GUI）：不建 enlighten 终端条，进度经 progress_cb 上报；
                    # CLI 模式：保持原 enlighten counter。
                    if self.progress_cb is not None or self.manager is None:
                        bar = None
                    else:
                        bar = self.manager.counter(
                            total=len(part["operations"]),
                            desc=f"{partition_name}",
                            unit="ops",
                        )

                    out_file = None
                    old_file = None
                    replaced = False
                    tmp_path = None
                    tasks = []
                    try:
                        safe_name = _safe_partition_name(partition_name)
                        final_path = os.path.join(self.out,
                                                  "%s.img" % safe_name)
                        tmp_path = "%s.tmp.%d.%d" % (final_path, os.getpid(),
                                                     id(self))
                        out_file = mtio.MTFile(tmp_path, "w")
                        if self.diff:
                            old_file = mtio.MTFile(
                                os.path.join(self.old, "%s.img" % safe_name),
                                "rb")

                        ops = part['operations']
                        tasks = []
                        for op in ops:
                            tasks.append(
                                executor.submit(
                                    self.do_op,
                                    partition_name,
                                    op,
                                    out_file, old_file, bar
                                )
                            )

                        if tasks:
                            try:
                                dones, _ = wait_interruptible(
                                    tasks,
                                    return_when=futures.FIRST_EXCEPTION)
                            except KeyboardInterrupt:
                                raise
                            except BaseException:
                                for t in tasks:
                                    t.cancel()
                                futures.wait(
                                    tasks,
                                    return_when=futures.ALL_COMPLETED)
                                raise
                            error = None
                            for t in dones:
                                if t.cancelled():
                                    continue
                                e = t.exception(0)
                                if e is not None:
                                    error = e
                                    break
                            if error is not None:
                                # 停止排队任务，并等已经运行的任务结束后
                                # 再关闭 out_file/old_file，避免并发写已关闭句柄。
                                for t in tasks:
                                    t.cancel()
                                futures.wait(
                                    tasks,
                                    return_when=futures.ALL_COMPLETED)
                                raise error

                        if self._cancel:
                            break
                        out_file.close()
                        out_file = None
                        if old_file is not None:
                            old_file.close()
                            old_file = None
                        self._verify_partition(part["partition"], tmp_path)
                        if self._cancel:
                            break
                        os.replace(tmp_path, final_path)
                        replaced = True
                    finally:
                        # 失败/取消时也必须释放句柄，否则 Windows 下文件被占，
                        # 重试与临时目录清理都会失败。
                        if tasks:
                            for t in tasks:
                                t.cancel()
                            futures.wait(
                                tasks,
                                return_when=futures.ALL_COMPLETED)
                        if out_file is not None:
                            out_file.close()
                        if old_file is not None:
                            old_file.close()
                        if (tmp_path and not replaced
                                and os.path.exists(tmp_path)):
                            try:
                                os.remove(tmp_path)
                            except OSError:
                                pass
                        if bar is not None:
                            bar.close()
                except KeyboardInterrupt:
                    try:
                        if bar is not None:
                            bar.close()
                        if self.manager is not None:
                            self.manager.stop()
                    except Exception:
                        pass
                    print('Stopping ...')
                    if sys.platform == 'win32':
                        os.kill(os.getpid(), signal.CTRL_BREAK_EVENT)
                    else:
                        os.kill(os.getpid(), signal.SIGKILL)
                    sys.exit(1)

    def _verify_partition(self, partition, path):
        """分区写完后校验 manifest 里声明的大小和 SHA256。"""
        info = partition.new_partition_info
        expected_hash = info.hash
        expected_size = info.size
        if not expected_hash and not expected_size:
            return
        actual_size = os.path.getsize(path)
        if expected_size and actual_size != expected_size:
            raise ValueError(
                "partition size mismatch: %s (%d != %d)"
                % (partition.partition_name, actual_size, expected_size))
        if expected_hash:
            digest = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.digest() != expected_hash:
                raise ValueError("partition hash mismatch: %s"
                                 % partition.partition_name)


    def parse_metadata(self):
        head_len = 4 + 8 + 8 + 4
        fp = self.base_off
        buffer = self.payloadfile.read(fp, head_len)
        fp += head_len
        if len(buffer) != head_len:
            raise ValueError("payload header truncated")
        magic = buffer[:4]
        if magic != b"CrAU":
            raise ValueError("not an Android OTA payload (bad magic)")

        file_format_version = u64(buffer[4:12])
        if file_format_version != 2:
            raise ValueError("unsupported payload format version %d"
                             % file_format_version)

        manifest_size = u64(buffer[12:20])

        metadata_signature_size = 0

        if file_format_version > 1:
            metadata_signature_size = u32(buffer[20:24])

        if manifest_size == 0:
            raise ValueError("payload manifest is empty")
        if manifest_size > MAX_MANIFEST_SIZE:
            raise ValueError("payload manifest too large")
        rel = fp - self.base_off
        if manifest_size > self.payload_size - rel:
            raise ValueError("payload manifest extends past payload")

        manifest = self.payloadfile.read(fp, manifest_size)
        if len(manifest) != manifest_size:
            raise ValueError("payload manifest truncated (%d < %d)"
                             % (len(manifest), manifest_size))
        fp += manifest_size
        if metadata_signature_size > MAX_SIGNATURE_SIZE:
            raise ValueError("payload metadata signature too large")
        rel = fp - self.base_off
        if metadata_signature_size > self.payload_size - rel:
            raise ValueError("payload metadata signature extends past payload")
        self.metadata_signature = self.payloadfile.read(fp, metadata_signature_size)
        if len(self.metadata_signature) != metadata_signature_size:
            raise ValueError("payload metadata signature truncated")
        fp += metadata_signature_size
        self.data_offset = fp - self.base_off
        self.dam = um.DeltaArchiveManifest()
        self.dam.ParseFromString(manifest)
        self.block_size = self.dam.block_size
        if self.block_size <= 0:
            raise ValueError("invalid payload block size")
        if not self.dam.partitions:
            raise ValueError("payload contains no partitions")

    def data_for_op(self, operation, out_file: mtio.MTIOBase, old_file: mtio.MTIOBase):
        offset = operation["offset"]
        length = operation["length"]
        op = operation["operation"]
        op: InstallOperation

        self._check_cancel()
        if length < 0:
            raise ValueError("operation data length is negative")
        if length > 0:
            payload_size = getattr(self, "payload_size", None)
            if (offset < 0 or
                    (payload_size is not None
                     and offset + length > payload_size)):
                raise ValueError("operation data outside payload")
        data = self.payloadfile.read(self.base_off + offset, length)
        self._check_cancel()

        # 显式校验：assert 在 python -O 下会被整段移除，刷入的镜像就不再校验。
        if op.data_sha256_hash and \
                hashlib.sha256(data).digest() != op.data_sha256_hash:
            raise ValueError("operation data hash mismatch")

        if op.type == InstallOperation.REPLACE_XZ:
            dec = lzma.LZMADecompressor()
            data = dec.decompress(data)
            if not dec.eof or dec.unused_data:
                raise ValueError("REPLACE_XZ data truncated or has trailing data")
            self._write_extents(out_file, op.dst_extents, data)
        elif op.type == InstallOperation.REPLACE_BZ:
            dec = bz2.BZ2Decompressor()
            data = dec.decompress(data)
            if not dec.eof or dec.unused_data:
                raise ValueError("REPLACE_BZ data truncated or has trailing data")
            self._write_extents(out_file, op.dst_extents, data)
        elif op.type == InstallOperation.REPLACE:
            self._write_extents(out_file, op.dst_extents, data)
        elif op.type == InstallOperation.SOURCE_COPY:
            if not self.diff:
                raise ValueError("SOURCE_COPY supported only for differential OTA")
            src = b"".join(
                old_file.read(ext.start_block * self.block_size,
                              ext.num_blocks * self.block_size)
                for ext in op.src_extents)
            self._verify_src_hash(op, src)
            self._write_extents(out_file, op.dst_extents, src)
        elif op.type in (InstallOperation.SOURCE_BSDIFF,
                         InstallOperation.BROTLI_BSDIFF):
            if not self.diff:
                raise ValueError(
                    "SOURCE_BSDIFF supported only for differential OTA")
            old_data = b"".join(
                old_file.read(ext.start_block * self.block_size,
                              ext.num_blocks * self.block_size)
                for ext in op.src_extents)
            self._verify_src_hash(op, old_data)
            patched = bsdiff4.core.patch(
                old_data, *bsdf2_read_patch(io.BytesIO(data)))
            self._write_extents(out_file, op.dst_extents, patched)
        elif op.type == InstallOperation.ZERO:
            for ext in op.dst_extents:
                self._write_zeros(out_file, ext.start_block * self.block_size,
                                  ext.num_blocks * self.block_size)
        elif op.type == InstallOperation.ZSTD:
            data = ZSTD_uncompress(data)
            self._write_extents(out_file, op.dst_extents, data)
        else:
            raise ValueError("Unsupported type = %d" % op.type)

    def _check_cancel(self):
        if getattr(self, "_cancel", False):
            raise futures.CancelledError()

    def _verify_src_hash(self, op, data):
        if op.src_sha256_hash and \
                hashlib.sha256(data).digest() != op.src_sha256_hash:
            raise ValueError("source data hash mismatch")

    def _write_extents(self, out_file, extents, data):
        """把 data 按 extents 顺序写入（一个 op 可以覆盖多个 extent）。"""
        pos = 0
        for ext in extents:
            self._check_cancel()
            n = ext.num_blocks * self.block_size
            chunk = data[pos:pos + n]
            if len(chunk) != n:
                raise ValueError(
                    "operation data shorter than dst extents (%d < %d)"
                    % (len(chunk), n))
            out_file.write(ext.start_block * self.block_size, chunk)
            pos += n
        if pos != len(data):
            raise ValueError(
                "operation data longer than dst extents (%d > %d)"
                % (len(data), pos))

    def _write_zeros(self, out_file, off, length):
        """分块写零，避免 ZERO op 一次性申请整段内存。"""
        block = _ZERO_BLOCK
        remain = length
        pos = off
        while remain > 0:
            self._check_cancel()
            n = min(remain, len(block))
            out_file.write(pos, block if n == len(block) else block[:n])
            pos += n
            remain -= n

    def do_op(self, partition_name, op, out_file, old_file, bar):
        #print('do op', partition_name, op)
        try:
            self._check_cancel()
            self.data_for_op(op, out_file, old_file)
            if bar is not None:
                bar.update(1)
            if self.progress_cb is not None:
                # 多线程安全地累加全局已完成 op 数，回调给 GUI 画整体进度条。
                with self._op_lock:
                    self._done_ops += 1
                    done, total = self._done_ops, self._total_ops
                    try:
                        self.progress_cb(done, total, partition_name)
                    except Exception:
                        pass
        except futures.CancelledError:
            pass

    def list_partitions_info(self):
        partitions_info = []
        for partition in self.dam.partitions:
            size_in_blocks = sum(ext.num_blocks for op in partition.operations for ext in op.dst_extents)
            size_in_bytes = size_in_blocks * self.block_size
            if size_in_bytes >= 1024**3:
                size_str = f"{size_in_bytes / 1024**3:.1f}GB"
            elif size_in_bytes >= 1024**2:
                size_str = f"{size_in_bytes / 1024**2:.1f}MB"
            else:
                size_str = f"{size_in_bytes / 1024:.1f}KB"
            
            partitions_info.append({
                "partition_name": partition.partition_name,
                "size_in_blocks": size_in_blocks,
                "size_in_bytes": size_in_bytes,
                "size_readable": size_str,
                "hash": partition.new_partition_info.hash.hex()
            })

        # 供进程内调用方（GUI）直接读取，无需解析 stdout。
        self.partitions_info = partitions_info
        
        # Output to JSON file
        output_file = os.path.join(self.out, "partitions_info.json")
        if(self.output_files):
            with open(output_file, "w") as f:
                json.dump(partitions_info, f, indent=4)

        # Print to console in a compact format
        readable_info = '\n'.join(f"{info['partition_name']}({info['size_readable']})" for info in partitions_info)
        print(f'Total {len(partitions_info)} partitions')
        print(readable_info)
        if(self.output_files): print(f"\nPartition information saved to {output_file}")
        return partitions_info

    def extract_and_display_metadata(self):
        # Try to extract and display the metadata file from the zip
        metadata_path = "META-INF/com/android/metadata"
        try:
            off, sz = get_zip_stored_entry_offset(self.payloadfile, metadata_path)
            data = self.payloadfile.read(off, sz)
            output_file = os.path.join(self.out, "metadata")
            with open(output_file, "wb") as f:
                f.write(data)
            print(data.decode('utf-8'))
            print(f"\nMetadata saved to {output_file}")
        except Exception as e:
            print(f"Failed to extract {metadata_path}: {e}")
