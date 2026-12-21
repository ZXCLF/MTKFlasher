# -*- coding: utf-8 -*-
"""ui.session 的解析器单测。

fixture 是一份真实的 mtkclient server 日志（tests/fixtures/server.log，MT6991
实机连接 + 读取分区表）。重点验证：设备字段解析、握手重试、进度百分比、GPT
分区表（XML-DA 冒号格式）、以及 clean() 对 ANSI 码的处理。
session.py 不碰设备、不碰 Qt，可完全离线测试。
"""
import os

from ui import session as sess

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "server.log")


def _log_text():
    with open(FIXTURE, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def _feed_all(kind="connect"):
    s = sess.Session(kind=kind)
    s.feed(_log_text())
    return s


# ---------------- clean() ----------------

def test_clean_strips_ansi():
    assert sess.clean("\x1b[31mStatus\x1b[0m") == "Status"


def test_clean_strips_control_chars():
    assert sess.clean("a\x00b\x08c\x7fd") == "abcd"


def test_clean_keeps_normal_text():
    assert sess.clean("Device detected :)") == "Device detected :)"


def test_raw_lines_are_bounded():
    s = sess.Session()
    for i in range(sess.MAX_RAW_LINES + 100):
        s.feed("line %d\n" % i)
    assert len(s.raw_lines) == sess.MAX_RAW_LINES
    assert s.raw_lines[-1] == "line %d" % (sess.MAX_RAW_LINES + 99)


# ---------------- 设备字段解析（真实日志行）----------------

def test_chip_parsed():
    s = _feed_all()
    assert s.device["chip"] == "MT6991(Dimensity 9400 Ultra)"


def test_hwcode_parsed():
    s = _feed_all()
    assert s.device["hwcode"] == "0x1357"


def test_hwver_and_swver_parsed():
    s = _feed_all()
    assert s.device["hwver"] == "0xca01"
    assert s.device["swver"] == "0x1"


def test_sbc_daa_parsed():
    s = _feed_all()
    assert s.device["sbc"] == "True"
    assert s.device["daa"] == "True"


def test_mode_parsed():
    s = _feed_all()
    assert s.device["mode"] == "regular"


def test_model_parsed():
    s = sess.Session()
    s.feed("Device model: MyPhone 1\n")
    assert s.device["model"] == "MyPhone 1"


def test_summary_combines_fields():
    s = _feed_all()
    text = s.summary()
    assert "MT6991" in text
    assert "0x1357" in text


# ---------------- 握手 / 步骤 ----------------

def test_handshake_fail_recorded_as_warning():
    s = _feed_all()
    assert any("握手失败" in w for w in s.warnings)


def test_waiting_recorded_as_warning():
    s = _feed_all()
    assert any("下载模式" in w for w in s.warnings)


def test_connect_steps_all_present():
    s = _feed_all()
    keys = [r["key"] for r in s.step_rows()]
    assert keys == ["handshake", "target", "da1", "da2", "sla", "gpt"]


# ---------------- 进度百分比 ----------------

def test_upload_progress_tracked():
    s = _feed_all()
    # 日志里有 DA 上传进度，最高到 100%
    assert s.progress == 100


def test_progress_event_emitted():
    s = sess.Session(kind="connect")
    events = s.feed("Progress: |████| 42.5% Upload: (0x1/0x2)\n")
    pcts = [e["value"] for e in events if e["type"] == "progress"]
    assert 42 in pcts


def test_progress_not_confused_by_plain_number():
    s = sess.Session()
    events = s.feed("HW code: 0x1357\n")
    assert not [e for e in events if e["type"] == "progress"]


def test_progress_ignored_for_unrelated_percentage():
    # 无关的百分比（如电量）不应驱动进度条
    s = sess.Session()
    events = s.feed("Battery level: 42.5%\n")
    assert not [e for e in events if e["type"] == "progress"]


def test_progress_counts_write_lines():
    # 引擎的写进度形如 "Progress: |...| 12.5% Write: (...)"
    s = sess.Session(kind="write")
    events = s.feed("Progress: |----------| 12.5% Write: (0x1000/0x2000)\n")
    assert [e["value"] for e in events if e["type"] == "progress"] == [12]


def test_progress_counts_erase_lines():
    s = sess.Session(kind="erase")
    events = s.feed("Progress: |----------| 30.0% Erasing: (0x1/0x2)\n")
    assert [e["value"] for e in events if e["type"] == "progress"] == [30]


# ---------------- GPT 分区表 ----------------

def test_gpt_partitions_parsed():
    s = _feed_all()
    # 实机 MT6991 共 97 个分区
    assert s.partition_count == 97
    assert "misc" in s.partition_meta
    assert "vbmeta_a" in s.partition_meta


def test_partition_meta_fields():
    s = _feed_all()
    m = s.partition_meta["misc"]
    assert m["offset"] == 0x8000
    assert m["size"] == 0x80000
    assert m["type"] == "EFI_BASIC_DATA"


def test_partition_sizes_recorded():
    s = _feed_all()
    assert s.partition_sizes["misc"] == 0x80000


def test_duplicate_partition_counted_once():
    s = _feed_all()
    # 同名分区第二次出现不再计数
    assert s.partition_count == len(set(s.partitions))


# ---------------- 错误 / 完成 ----------------

def test_da_fail_sets_failed():
    s = sess.Session()
    s.feed("Failed to upload da\n")
    assert s.failed
    assert any("DA 加载失败" in e for e in s.errors)


def test_partition_missing_marks_failed():
    # 引擎 da_write 找不到分区只打日志、退出码仍为 0；解析器必须判失败，
    # 否则 UI 会把"根本没写进去"显示成完成。
    s = sess.Session(kind="write")
    s.feed("mtkclient.Library.DA.mtk_da_handler - Error: "
           "Couldn't detect partition: boot_a\n")
    assert s.failed
    assert any("Couldn't detect partition" in e for e in s.errors)
    assert s.step_map["op"].status == "fail"


def test_write_failed_marks_failed():
    s = sess.Session(kind="write")
    s.feed("Failed to write boot.img to sector 8 with sector count 2048.\n")
    assert s.failed


def test_begin_command_clears_previous_failure():
    s = sess.Session(kind="write")
    s.feed("Error: Couldn't detect partition: boot_a\n")
    assert s.failed and s.errors
    s.begin_command()
    assert not s.failed
    assert s.errors == [] and s.warnings == []


def test_sla_rejected_marks_fail():
    s = sess.Session()
    s.feed("SLA Signature was not accepted.\n")
    assert s.failed
    assert s.step_map["sla"].status == "fail"
    assert any("SLA" in e for e in s.errors)


def test_finish_nonzero_marks_fail():
    s = sess.Session()
    s._set("da2", "running")
    s.finish(rc=1)
    assert s.failed
    assert s.step_map["da2"].status == "fail"


def test_finish_timeout_marks_fail():
    s = sess.Session()
    s._set("handshake", "running")
    s.finish(rc=0, timed_out=True)
    assert s.failed
    assert s.step_map["handshake"].status == "fail"


def test_finish_ok_marks_remaining_ok():
    s = _feed_all()
    s.finish(rc=0)
    assert s.finished_ok
    assert all(r["status"] == "ok" for r in s.step_rows())


# ---------------- 失败判定：引擎每条失败路径都必须置 failed ----------------
# 引擎写/读/擦失败只打日志、退出码仍是 0，GUI 只认解析器的 failed 标记。
# 此前正则只匹配 "Failed to write ... to sector"，于是：
#   - r/ro 读失败 -> 半截镜像被登记成有效备份（SHA256 自洽，恢复必然放行）；
#   - e/es 擦除失败 -> 显示"完成"，用户以为数据已抹除；
#   - wo 裸写失败  -> preloader / GPT 裸写显示成功（引擎随后 close()->exit(0)，rc 也是 0）。
ENGINE_FAILURE_LINES = [
    "Failed to write /tmp/boot.img to sector 8 with sector count 2048.",
    "Failed to write /tmp/gpt.img to offset 0x0 with length 0x10000.",
    "Failed to write data to flash",
    "Failed to dump sector 8 with sector count 2048 as /tmp/boot.bin.",
    "Failed to dump offset 0x0 with length 0x10000 as /tmp/primary.bin.",
    "Failed to format sector 8 with sector count 2048.",
    "ERROR: Error on format: 0x40040004",
]


def test_every_engine_failure_line_marks_failed():
    for line in ENGINE_FAILURE_LINES:
        s = sess.Session(kind="read")
        s.feed(line + "\n")
        assert s.failed, line
        assert s.errors, line


def test_engine_success_lines_do_not_mark_failed():
    # 反过来也要锁：成功行不能被误判成失败（否则每次正常操作都报失败）。
    for line in (
        "Dumped sector 8 with sector count 2048 as /tmp/boot.bin.",
        "Wrote /tmp/boot.img to sector 8 with sector count 2048.",
        "Wrote /tmp/gpt.img to offset 0x0 with length 0x10000.",
        "Formatted sector 8 with sector count 2048.",
        "All partitions were dumped",
    ):
        s = sess.Session(kind="read")
        s.feed(line + "\n")
        assert not s.failed, line
        assert not s.errors, line


def test_begin_command_resets_the_partition_table():
    """分区表按命令重建：GPT 重建后再 printgpt 不能得到「旧表 ∪ 新表」。

    旧分区的偏移/大小若残留，恢复前的容量校验和按名擦除的扇区数都会拿它算。
    设备信息是整机属性，必须跨命令保留。
    """
    s = _feed_all()
    assert s.partition_meta and s.partitions
    chip = s.device["chip"]

    s.begin_command()

    assert s.partition_meta == {}
    assert s.partitions == []
    assert s.partition_sizes == {}
    assert s.partition_count == 0
    assert s.device["chip"] == chip


def test_partition_event_carries_offset_and_size():
    """流式事件必须带 offset/size/type（真实日志行）。

    曾经事件只有 name/count：分区表页在解析过程中整列显示 0x0 / 0 B，
    而 self.meta 被存成不含 size 的字典，流式期间按名擦除会拿不到扇区数。
    """
    s = sess.Session(kind="connect")
    events = s.feed(
        "misc:                Offset 0x0000000000008000, "
        "Length 0x0000000000080000, Flags 0x0000000000000000, "
        "UUID 00000000-39c2-4488-b09b-00cb43c9ccd4, Type EFI_BASIC_DATA\n")
    ev = next(e for e in events if e["type"] == "partition")
    assert ev["offset"] == 0x8000
    assert ev["size"] == 0x80000
    assert ev["part_type"] == "EFI_BASIC_DATA"
