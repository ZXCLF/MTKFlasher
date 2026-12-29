import os
import json
import sys
import shlex
import shutil
import atexit
import argparse
import subprocess
import tempfile
import struct
import threading

import colorama
colorama.init(autoreset=True)

# Local modifications in MTKFlasher (not upstream):
# - pack all partitions from super_def, including existing B-slot placeholders;
#   --abab only synthesizes missing B slots and derives the B group from the
#   A group instead of hardcoding qti_dynamic_partitions_b.
# - convert sparse override images before sizing.
# - verify metadata by default when super_meta is available, including sparse
#   output, and write super.img atomically.
VERSION_STRING = 'v1.0.1'
DEBUG_ENABLED = False

PROGRESS_PREFIX = '@@SUPER@@'
_STDOUT_LOCK = threading.Lock()

# super.img 的布局：4096 字节保留区 + 主/备 geometry 各 4096 字节，
# 主 metadata 从 12288 开始。官方的 super_meta.raw 是“geometry + metadata”，
# 对应 super.img 里从 8192 开始的那一段（备用 geometry + 主 metadata）。
METADATA_VERIFY_OFFSET = 8192


def bright_text(text: str) -> str:
    return f"{colorama.Style.BRIGHT}{text:8}{colorama.Style.NORMAL}"


def path_exists(path: str) -> bool:
    """校验必需路径：缺失直接退出。可选的路径请用 os.path.exists()。"""
    if os.path.exists(path):
        msg_debug(f'Path found {bright_text(path)}')
        return True
    else:
        msg_error(f'Path not found {bright_text(path)}')
        sys.exit(-1)


def msg_debug(msg: str) -> None:
    if DEBUG_ENABLED:
        print(f"[-] {msg}")


def msg_info(msg: str) -> None:
    print(f"{colorama.Fore.CYAN}[*] {msg}{colorama.Style.RESET_ALL}")


def msg_warn(msg: str) -> None:
    print(f"{colorama.Fore.YELLOW}[!] {msg}{colorama.Style.RESET_ALL}")


def msg_error(msg: str, rtn=False) -> str:
    out = f"{colorama.Fore.RED}[x] {msg}{colorama.Style.RESET_ALL}"
    if rtn:
        return out
    else:
        print(out)
        return ''


def emit_progress(percent: int, text: str = '') -> None:
    """向 GUI 上报进度；percent=-1 表示不确定进度。"""
    text = ' '.join(str(text).split())
    with _STDOUT_LOCK:
        print(f'{PROGRESS_PREFIX}{int(percent)}\t{text}', flush=True)


def align_up(n: int, align_size: int = 4096) -> int:
    if align_size <= 0:
        raise ValueError(f'align_size must be positive, got {align_size}')
    return ((n + align_size - 1) // align_size) * align_size


def exe_cmd(cmd: list[str], progress_path=None, progress_total=0,
            progress_cb=None) -> None:
    try:
        msg_info(f'EXEC CMD: {shlex.join(cmd)}')
        # 实时转发子进程输出：lpmake 在大镜像上耗时很长，不能等结束才显示。
        # errors='replace'：工具输出的路径可能不是 UTF-8（Windows 中文目录），
        # 默认 strict 解码会让整个打包以 EXEC EXCEPTION 失败。
        creationflags = (getattr(subprocess, 'CREATE_NO_WINDOW', 0)
                         if os.name == 'nt' else 0)
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors='replace', bufsize=1,
            creationflags=creationflags)
        stop = threading.Event()
        poller = None
        if progress_path and progress_total and progress_cb:
            def poll():
                last = -1
                while not stop.wait(0.25):
                    try:
                        done = os.path.getsize(progress_path)
                    except OSError:
                        done = 0
                    done = min(done, progress_total)
                    if done == last:
                        continue
                    last = done
                    try:
                        progress_cb(done, progress_total)
                    except Exception:
                        pass
            poller = threading.Thread(target=poll, daemon=True)
            poller.start()
        try:
            for line in proc.stdout:
                with _STDOUT_LOCK:
                    print(line, end='', flush=True)
            rc = proc.wait()
        finally:
            stop.set()
            if poller is not None:
                poller.join(timeout=1)
        if rc != 0:
            msg_error(f'EXEC failed (rc={rc})')
            sys.exit(-1)
    except Exception as e:
        msg_error(f'EXEC EXCEPTION: {str(e)}')
        sys.exit(-1)


def is_sparse_image(part_path: str) -> bool:
    with open(part_path, 'rb') as f:
        magic = f.read(4)
    return magic == b'\x3A\xFF\x26\xED'


def sparse_expanded_size(path: str) -> int:
    """返回 sparse 镜像展开后的字节数；无效镜像返回 0。"""
    try:
        with open(path, 'rb') as f:
            header = f.read(28)
        if len(header) < 28:
            return 0
        magic, _major, _minor, _fh, _ch, blk_sz, total_blks, _tc, _ck = (
            struct.unpack('<IHHHHIIII', header))
        if magic != 0xED26FF3A:
            return 0
        return total_blks * blk_sz
    except (OSError, struct.error):
        return 0


def read_sparse_range(path: str, offset: int, length: int) -> bytes:
    """读取 Android sparse 镜像 [offset, offset+length)，不展开整个镜像。

    只读取 metadata 校验需要的几 KB，避免为校验再展开 GB 级 super.img。
    """
    end = offset + length
    out = bytearray()
    with open(path, 'rb') as f:
        header = f.read(28)
        if len(header) < 28:
            raise ValueError('sparse header truncated')
        (magic, _major, _minor, file_hdr_sz, chunk_hdr_sz, blk_sz,
         _total_blks, total_chunks, _checksum) = struct.unpack('<IHHHHIIII',
                                                              header)
        if magic != 0xED26FF3A:
            raise ValueError('not an Android sparse image')
        if file_hdr_sz > 28:
            f.seek(file_hdr_sz)
        out_pos = 0
        for _ in range(total_chunks):
            if out_pos >= end:
                break
            chunk = f.read(chunk_hdr_sz)
            if len(chunk) < 12:
                raise ValueError('sparse chunk header truncated')
            chunk_type, _reserved, chunk_sz, total_sz = struct.unpack_from(
                '<HHII', chunk, 0)
            data_size = chunk_sz * blk_sz
            payload_size = total_sz - chunk_hdr_sz
            chunk_start = out_pos
            chunk_end = out_pos + data_size
            if chunk_end <= offset:
                if payload_size > 0:
                    f.seek(payload_size, 1)
                out_pos = chunk_end
                continue
            overlap_start = max(offset, chunk_start)
            overlap_end = min(end, chunk_end)
            rel_start = overlap_start - chunk_start
            need = overlap_end - overlap_start
            if chunk_type == 0xCAC1:          # RAW
                if rel_start > 0:
                    f.seek(rel_start, 1)
                data = f.read(need)
                if len(data) != need:
                    raise ValueError('sparse RAW chunk truncated')
                out.extend(data)
                remaining = payload_size - rel_start - need
                if remaining > 0:
                    f.seek(remaining, 1)
            elif chunk_type == 0xCAC2:        # FILL
                fill = f.read(4)
                if len(fill) < 4:
                    raise ValueError('sparse FILL chunk truncated')
                # FILL 是 4 字节模式在整个 chunk 上循环；从 rel_start 开始时
                # 必须保持相位，否则跨 chunk 的读取会错位。
                reps = (rel_start + need + 3) // 4
                out.extend((fill * reps)[rel_start:rel_start + need])
                if payload_size > 4:
                    f.seek(payload_size - 4, 1)
            elif chunk_type == 0xCAC3:        # DONT_CARE
                out.extend(b'\x00' * need)
                if payload_size > 0:
                    f.seek(payload_size, 1)
            elif chunk_type == 0xCAC4:        # CRC32
                if payload_size > 0:
                    f.seek(payload_size, 1)
            else:
                raise ValueError(f'unknown sparse chunk type 0x{chunk_type:x}')
            out_pos = chunk_end
    if len(out) != length:
        raise ValueError('sparse image does not cover requested range')
    return bytes(out)


def prepare_raw_image(src_path: str, temp_dir: str, label: str,
                      progress_cb=None) -> str:
    """返回可直接交给 lpmake 的 raw 路径；sparse 镜像先展开到 temp_dir。"""
    if not os.path.exists(src_path):
        msg_error(f'Partition image not found {bright_text(src_path)}')
        sys.exit(-1)
    if is_sparse_image(src_path):
        raw_path = os.path.join(temp_dir, f'raw_{label}')
        total = sparse_expanded_size(src_path)
        exe_cmd(['simg2img', src_path, raw_path],
                progress_path=raw_path if total else None,
                progress_total=total, progress_cb=progress_cb)
        return raw_path
    return src_path


def resolve_super_meta(arg_path: str, super_meta_path: str) -> str:
    """解析 super_meta 路径；兼容指向真正 .raw 文件的小文本指针文件。"""
    path = os.path.join(arg_path, *str(super_meta_path).split('/'))
    try:
        if os.path.exists(path) and os.path.getsize(path) < 4096:
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                name = f.read().strip()
            if name and '\n' not in name:
                candidate = os.path.join(os.path.dirname(path),
                                         *name.split('/'))
                if os.path.exists(candidate):
                    return candidate
    except OSError:
        pass
    return path


def verify_super_meta(super_meta_raw: str, super_img_path: str) -> None:
    with open(super_meta_raw, 'rb') as f:
        original_meta = f.read()
    if is_sparse_image(super_img_path):
        meta_raw = read_sparse_range(super_img_path, METADATA_VERIFY_OFFSET,
                                     len(original_meta))
    else:
        with open(super_img_path, 'rb') as f:
            f.seek(METADATA_VERIFY_OFFSET)
            meta_raw = f.read(len(original_meta))
    if meta_raw == original_meta:
        msg_info(f'{bright_text(super_meta_raw)} MATCH')
        return
    msg_error(f'{bright_text(super_meta_raw)} NOT MATCH !!!')
    msg_error('super.img layout does not match super_meta; aborting')
    sys.exit(-1)


def super_packer(args: argparse.Namespace) -> None:
    if DEBUG_ENABLED:
        print(args)
    # 临时目录必须自成一体：旧实现固定用 CWD 下的 ".temp" 并**递归清空**它，
    # 而本工具是文档里可直接运行的 CLI，CWD 是用户的当前目录/固件包目录——
    # 那里若有同名目录会被无确认删光。改为每次新建一个唯一子目录，只创建、
    # 不删除既有内容；仍放在 CWD 下（而非系统临时目录），这样上层
    # （Super 重组页）中止时清理它的工作目录即可连带回收这些 GB 级中间镜像。
    temp_dir = tempfile.mkdtemp(prefix=".temp_", dir=os.getcwd())
    atexit.register(shutil.rmtree, temp_dir, True)
    # =========================== preparation ===========================
    # check args
    arg_path = args.path
    arg_binpath = args.binpath
    arg_preload = args.preload
    arg_company = args.company
    arg_vab = args.vab
    arg_mslots = args.mslots
    arg_sparse = args.sparse
    arg_abab = args.abab
    arg_fullota = args.fullota

    # ========================== pack mode set ===========================
    path_exists(arg_path)
    # 0: domestic
    # 1: fullota whit domestic
    # 2: fullota whit json
    if os.path.isdir(arg_path) and arg_fullota is None:
        pack_mode = 0
        msg_info('Pack mode: domestic')
    elif os.path.isdir(arg_path) and arg_fullota is not None:
        pack_mode = 1
        msg_info('Pack mode: full ota whit domestic')
    elif os.path.isfile(arg_path) and arg_fullota is not None:
        pack_mode = 2
        msg_info('Pack mode: full ota whit super_def.json')
    else:
        msg_error('Invalid pack mode!')
        sys.exit(-1)

    # =========================== path check ===========================
    if arg_preload is not None:
        path_exists(arg_preload)
    if arg_company is not None:
        path_exists(arg_company)
    if arg_fullota is not None:
        path_exists(arg_fullota)
    if arg_binpath is not None and os.path.isdir(arg_binpath):
        os.environ['PATH'] = f"{arg_binpath}{os.pathsep}{os.environ['PATH']}"
        # On Linux the bundled simg2img/img2simg/ext2simg/append2simg are linked
        # against libc++, so inject the bundled libc++ runtime (lib/ subdir)
        # into LD_LIBRARY_PATH so the loader can find libc++.so / libc++abi.so.
        if os.name == 'posix':
            bundled_lib = os.path.join(arg_binpath, 'lib')
            if os.path.isdir(bundled_lib):
                ld_path = os.environ.get('LD_LIBRARY_PATH', '')
                os.environ['LD_LIBRARY_PATH'] = (
                    f"{bundled_lib}{os.pathsep}{ld_path}" if ld_path
                    else bundled_lib)
                msg_debug(f'LD_LIBRARY_PATH += {bundled_lib}')


    # =========================== check necessary tools ===========================
    necessary_tools = ('lpmake', 'simg2img')
    contains_all_tools = True
    for tool in necessary_tools:
        if shutil.which(tool) is None:
            msg_error(f'Tool not found {bright_text(tool)}')
            contains_all_tools = False
        else:
            msg_info(
                f'Tool found {bright_text(tool)} : {shutil.which(tool)}')
    if not contains_all_tools:
        msg_warn('Some necessary tools are missing, exiting...')
        sys.exit(-1)

    # =========================== get super def config ===========================
    if pack_mode == 0 or pack_mode == 1:
        nvid = 0
        version_info_path = os.path.join(arg_path, 'version_info.txt')
        if os.path.exists(version_info_path):
            with open(version_info_path, 'r', encoding='utf-8-sig') as f:
                temp = f.read()
            json_version_info = json.loads(temp)
            nvid = json_version_info[0]['nv_id']
            # version_info.txt 里 nv_id 是字符串（如 "10010111"），统一转成整数
            if isinstance(nvid, str):
                if not nvid.isdigit():
                    msg_error(f'Invalid nv_id: {nvid}')
                    sys.exit(-1)
                nvid = int(nvid)
            msg_info(f'nv_id : {nvid}')
        super_def_path = os.path.join(
            arg_path, 'META', f'super_def.{nvid:08d}.json')
        path_exists(super_def_path)
        with open(super_def_path, 'r') as f:
            sd = json.load(f)
        msg_info(f'Pack mode: {pack_mode}  use {super_def_path}')
    elif pack_mode == 2:
        super_def_path = arg_path
        with open(super_def_path, 'r') as f:
            sd = json.load(f)
        msg_info(f'Pack mode: {pack_mode}  use {super_def_path}')

    emit_progress(0, '准备合成 super.img')

    # =====================================================================
    # ========================== lpmake command ===========================
    # =====================================================================
    lpmake_cmd = ['lpmake']
    if arg_vab:
        lpmake_cmd.append('--virtual-ab')
    if arg_sparse:
        lpmake_cmd.append('--sparse')

    super_meta_path = sd['super_meta']['path']
    metadata_size = sd['super_meta']['size']
    metadata_slots = arg_mslots
    lpmake_cmd.append('--metadata-size')
    lpmake_cmd.append(str(metadata_size))
    lpmake_cmd.append('--metadata-slots')
    lpmake_cmd.append(str(metadata_slots))

    # ========================== set block device ==========================
    block_size = int(sd['block_devices'][0]['block_size'])
    lpmake_cmd.append('--block-size')
    lpmake_cmd.append(str(block_size))
    device_size = sd['block_devices'][0]['size']
    device_aligment = sd["block_devices"][0]["alignment"]
    lpmake_cmd.append('--device')
    lpmake_cmd.append(f'super:{device_size}:{device_aligment}')

    # ============================ add groups ==============================
    declared_groups = {'default'}
    for group in sd['groups']:
        group_name = group['name']
        declared_groups.add(group_name)
        if group_name != 'default':
            maximum_size = group['maximum_size']
            lpmake_cmd.append('--group')
            lpmake_cmd.append(f'{group_name}:{maximum_size}')

    # ============================ add partitions ==========================
    def is_placeholder(partition):
        part_name = partition['name']
        if pack_mode in (1, 2):
            # FULL_OTA 只提供 A 槽镜像，B 槽是 0 大小占位
            return part_name.endswith('_b')
        return part_name.endswith('_b') and not partition.get('path')

    def add_partition(part_name, group_name, final_size, raw_image_path=None):
        if group_name not in declared_groups:
            msg_error(f'Partition {part_name} references undeclared group '
                      f'{group_name}')
            sys.exit(-1)
        lpmake_cmd.extend([
            '--partition', f'{part_name}:readonly:{final_size}:{group_name}',
        ])
        if raw_image_path is not None:
            lpmake_cmd.extend(['--image', f'{part_name}={raw_image_path}'])

    # 官方 metadata 的分区表是 a/b 交错排列（system_a, system_b,
    # system_ext_a, system_ext_b, ...），而 super_def 通常把所有 _a 写在一起、
    # 所有 _b 写在一起。按 A 槽顺序把对应的 B 槽插到后面，才能与 super_meta
    # 逐字节一致。--abab 时如果 B 槽条目不存在，在这里补 0 大小占位。
    partitions = list(sd['partitions'])
    if any(p['name'].endswith('_a') for p in partitions):
        by_name = {p['name']: p for p in partitions}
        ordered = []
        seen = set()
        for partition in partitions:
            part_name = partition['name']
            if not part_name.endswith('_a'):
                continue
            ordered.append(partition)
            seen.add(part_name)
            b_name = part_name[:-2] + '_b'
            b_partition = by_name.get(b_name)
            if b_partition is None and arg_abab:
                a_group = partition['group_name']
                b_group = None
                if (a_group.endswith('_a')
                        and a_group[:-2] + '_b' in declared_groups):
                    b_group = a_group[:-2] + '_b'
                elif 'qti_dynamic_partitions_b' in declared_groups:
                    b_group = 'qti_dynamic_partitions_b'
                else:
                    b_groups = [g for g in declared_groups
                                if g.endswith('_b')]
                    if len(b_groups) == 1:
                        b_group = b_groups[0]
                if b_group is None:
                    msg_error(f'Cannot determine B-slot group for {part_name}; '
                              f'add a matching _b group or list {b_name} in '
                              f'super_def.json')
                    sys.exit(-1)
                b_partition = {'name': b_name, 'group_name': b_group}
                by_name[b_name] = b_partition
            if b_partition is not None:
                ordered.append(b_partition)
                seen.add(b_name)
        for partition in partitions:
            if partition['name'] not in seen:
                ordered.append(partition)
                seen.add(partition['name'])
        partitions = ordered

    image_steps = sum(1 for p in partitions if not is_placeholder(p))
    step_index = 0
    for partition in partitions:
        part_name = partition['name']
        group_name = partition['group_name']
        if is_placeholder(partition):
            add_partition(part_name, group_name, 0)
            continue

        step_index += 1
        base_pct = 40.0 * (step_index - 1) / max(1, image_steps)
        span_pct = 40.0 / max(1, image_steps)
        emit_progress(int(base_pct), f'展开 {part_name}')

        def on_convert(done, total, _name=part_name, _base=base_pct,
                       _span=span_pct):
            frac = (done / total) if total else 1.0
            emit_progress(min(39, int(_base + frac * _span)),
                          f'展开 {_name}')

        part_size = partition.get('size', 0)
        if pack_mode == 0:
            if not partition.get('path'):
                msg_error(f'Partition {part_name} has no path in super_def.json')
                sys.exit(-1)
            path_in_def = str(partition['path'])
            path_in_def = os.path.join(*path_in_def.split('/'))
            part_path = os.path.join(arg_path, path_in_def)
        else:
            base = part_name[:-2] if part_name.endswith('_a') else part_name
            part_path = os.path.join(arg_fullota, f'{base}.img')

        # custom image overrides: my_preload via --preload, my_company via --company
        override = None
        if part_name.startswith('my_preload') and arg_preload is not None:
            override = arg_preload
            msg_info(f'Using {arg_preload} for {part_name}')
        elif part_name.startswith('my_company') and arg_company is not None:
            override = arg_company
            msg_info(f'Using {arg_company} for {part_name}')

        source = override if override is not None else part_path
        raw_image_path = prepare_raw_image(
            source, temp_dir, part_name, progress_cb=on_convert)
        emit_progress(min(39, int(base_pct + span_pct)),
                      f'展开 {part_name}')

        real_size = os.path.getsize(raw_image_path)
        align_size = align_up(real_size, block_size)
        if pack_mode in (1, 2):
            final_size = align_size
        elif part_name.startswith('my_preload') and arg_preload is not None:
            final_size = align_size
        elif int(part_size) == int(align_size):
            final_size = align_size
        else:
            msg_error(f'{part_name} size mismatch! '
                      f'def={part_size} aligned={align_size}')
            sys.exit(-1)
        msg_debug(f'{part_name} def size: {part_size} origin: {real_size} '
                  f'aligned: {align_size}')
        add_partition(part_name, group_name, final_size, raw_image_path)

    # generate super.img path
    if pack_mode == 0:
        super_img_path = os.path.join(arg_path, 'IMAGES', 'super.img')
    else:
        super_img_path = os.path.join(arg_fullota, 'super.img')
    if os.path.exists(super_img_path):
        msg_warn(f'Overwriting existing {bright_text(super_img_path)}')
    # 先写同目录临时文件，校验通过后再原子替换；失败时保留旧 super.img。
    tmp_output = f'{super_img_path}.tmp.{os.getpid()}'
    if os.path.exists(tmp_output):
        try:
            os.remove(tmp_output)
        except OSError:
            pass
    lpmake_cmd.append('--output')
    lpmake_cmd.append(tmp_output)
    msg_warn(shlex.join(lpmake_cmd))

    try:
        if arg_sparse:
            emit_progress(-1, '写入 sparse super.img')
            exe_cmd(lpmake_cmd)
        else:
            emit_progress(40, '写入 super.img')
            output_total = int(device_size)

            def on_lpmake(done, total):
                pct = 40 + (int(done * 60 / total) if total else 0)
                emit_progress(min(99, pct), '写入 super.img')

            exe_cmd(lpmake_cmd, progress_path=tmp_output,
                    progress_total=output_total, progress_cb=on_lpmake)

        # ========================== verify handling =======================
        print()
        skip_reasons = []
        if arg_fullota is not None:
            skip_reasons.append('--fullota')
        if arg_preload is not None:
            skip_reasons.append('--preload')
        if arg_company is not None:
            skip_reasons.append('--company')
        if skip_reasons:
            msg_warn('Skip verify: ' + ', '.join(skip_reasons))
        else:
            super_meta_raw = resolve_super_meta(arg_path, super_meta_path)
            if not os.path.exists(super_meta_raw):
                msg_warn('Skip verify: super_meta not found '
                         f'{bright_text(super_meta_raw)}')
            else:
                msg_info(f'{bright_text(super_meta_raw)} verify start...')
                verify_super_meta(super_meta_raw, tmp_output)

        os.replace(tmp_output, super_img_path)
    except BaseException:
        if os.path.exists(tmp_output):
            try:
                os.remove(tmp_output)
            except OSError:
                pass
        raise

    emit_progress(100, '完成')

    # END
    msg_info('Super packing completed!')


class MyArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        if len(sys.argv) == 1:
            self.print_help(sys.stderr)
            sys.exit(2)
        sys.stderr.write(
            msg_error(f'error: {message}\n\n')
        )
        self.print_help(sys.stderr)
        sys.exit(2)


class SmartFormatter(argparse.RawDescriptionHelpFormatter, argparse.ArgumentDefaultsHelpFormatter):
    pass


def parse_args():
    logo = f'''
╔═╗╔═╗╦  ╦ ╦╔═╗  ╔═╗╦ ╦╔═╗╔═╗╦═╗  ╔═╗╔═╗╔═╗╦╔═╔═╗╦═╗
║ ║╠═╝║  ║ ║╚═╗  ╚═╗║ ║╠═╝║╣ ╠╦╝  ╠═╝╠═╣║  ╠╩╗║╣ ╠╦╝
╚═╝╩  ╩═╝╚═╝╚═╝  ╚═╝╚═╝╩  ╚═╝╩╚═  ╩  ╩ ╩╚═╝╩ ╩╚═╝╩╚═ {VERSION_STRING}
A super packer for oplus zip
by AaronXenos (https://github.com/AaronXenos)
'''
    print(logo[1:], end='')

    # Pick the bundled partition tools matching the running OS. Resolve the
    # default relative to this script's directory so it works no matter where
    # the tool is invoked from. When frozen (PyInstaller exe) there is no
    # source tree, so fall back to the plain folder name next to the exe.
    bundled_dir = 'partition_tools' if os.name == 'nt' else 'partition_tools_linux'
    if getattr(sys, 'frozen', False):
        default_binpath = bundled_dir
    else:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        default_binpath = os.path.join(script_dir, bundled_dir)

    example_text = '''Examples:
    1. Pack super from domestic folder:
        
        oplus_super_packer --path ./XXXdomestic_11_15.0.0.850

    2. Pack super from full ota with domestic folder:
        
        oplus_super_packer --path ./XXXdomestic_11_15.0.0.850 --fullota ./FULL_OTA 

    3. Pack super from full ota with super_def.json:
        
        oplus_super_packer --path ./super_def.json --fullota ./FULL_OTA
'''
    parser = MyArgumentParser(
        description='A super packer for oplus zip',
        epilog=example_text,
        usage='oplus_super_packer [options]',
        formatter_class=SmartFormatter
    )

    # path options
    parser.add_argument('--path', type=str, required=True, metavar='PATH',
                        help='Working folder/file path.')
    parser.add_argument('-b', '--binpath', type=str, default=default_binpath, metavar='PATH',
                        help='path to partition tools (default depends on OS)')
    parser.add_argument('--preload', type=str, default=None, metavar='PATH',
                        help='path to my_preload image')
    parser.add_argument('--company', type=str, default=None, metavar='PATH',
                        help='path to my_company image')
    # lpmake options
    parser.add_argument('--vab', action=argparse.BooleanOptionalAction, default=True,
                        help='lpmake option: --virtual-ab (use --no-vab to disable)')
    parser.add_argument('--mslots', type=int, choices=[2, 3], default=3,
                        help='lpmake option: --metadata-slots')
    parser.add_argument('--sparse', action='store_true',
                        help='lpmake option: --sparse')
    # other options
    parser.add_argument('--abab', action='store_true',
                        help='add missing B-slot placeholders (layout as super_meta.raw)')
    parser.add_argument('--fullota', type=str, default=None, metavar='PATH',
                        help='pack super from FULL_OTA')
    parser.add_argument('-vv', '--verbose', action='store_true',
                        help='enable verbose output')
    parser.add_argument('-v', '--version', action='version',
                        version=f'oplus_super_packer {VERSION_STRING}')
    args = parser.parse_args()
    if args.verbose:
        global DEBUG_ENABLED
        DEBUG_ENABLED = True
    return args


if __name__ == "__main__":
    try:
        args = parse_args()
        super_packer(args)
    except Exception as e:
        msg_error(f'EXCEPTION: {str(e)}')
        sys.exit(-1)
