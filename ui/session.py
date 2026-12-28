# -*- coding: utf-8 -*-
"""mtkclient 输出解析：设备信息 / 步骤时间线 / 进度 / 分区表。

纯逻辑、不依赖 Qt。把子进程的原始输出逐段喂给 Session.feed()，得到结构化事件
（设备字段、步骤状态、进度、分区），界面只消费这些事件。
"""
import re
from collections import deque

from .util import ANSI_RE, PCT_RE

MAX_RAW_LINES = 5000

RE_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 设备 / DA 阶段
RE_DEVICE = re.compile(r"Device detected")
RE_MODE = re.compile(r"Detected (\w+) mode")
RE_CPU = re.compile(r"CPU:\s+(.+?)\s*$")
RE_MODEL = re.compile(r"(?:Device model|Model):\s*(.+?)\s*$", re.I)
RE_HWCODE = re.compile(r"HW code:\s+(0x[0-9A-Fa-f]+)")
RE_HWSUB = re.compile(r"HW subcode:\s+(0x[0-9A-Fa-f]+)")
RE_HWVER = re.compile(r"HW Ver:\s+(0x[0-9A-Fa-f]+)")
RE_SWVER = re.compile(r"SW Ver:\s+(0x[0-9A-Fa-f]+)")
RE_SBC = re.compile(r"SBC enabled:\s+(True|False)")
RE_DAA = re.compile(r"DAA enabled:\s+(True|False)")
RE_TARGETCFG = re.compile(r"Target config:\s+(0x[0-9A-Fa-f]+)")
RE_DA1 = re.compile(r"Uploading (?:xflash )?stage 1|Sending stage 1")
RE_DA1OK = re.compile(r"DA Stage 1 successfully loaded|stage 1 was uploaded")
RE_DA2 = re.compile(r"Uploading stage 2|Sending stage 2")
RE_DA2OK = re.compile(r"Successfully (?:booted to|uploaded) stage 2|DA Stage 2 successfully")
RE_SLA_OK = re.compile(r"SLA (?:Signature|Key) was accepted")
RE_SLA_FAIL = re.compile(r"SLA (?:Signature|Key) was not accepted")

# GPT / 分区
RE_GPT = re.compile(r"GPT Table:")
RE_DISK = re.compile(r"Total disk size:\s*(0x[0-9A-Fa-f]+)")
RE_TOTAL = re.compile(r"Total disk size:\s*0x[0-9A-Fa-f]+,\s*sectors:\s*(0x[0-9A-Fa-f]+)")
# 分区行有两种打印格式：名字带冒号（XML DA）或名字后直接是空格（legacy DA）。
RE_PART = re.compile(r"^([^\s:]+):?\s+Offset 0x([0-9A-Fa-f]+),\s+Length 0x([0-9A-Fa-f]+)"
                     r"(?:,\s+Flags 0x([0-9A-Fa-f]+))?"
                     r"(?:,\s+UUID (\S+))?"
                     r"(?:,\s+Type (.+?))?\s*$")

# 进度 / 结果
RE_DUMP = re.compile(r"Dumped sector (\d+) with sector count (\d+) as (.+?)\.")
RE_SAVED = re.compile(r"Successfully (?:saved|wrote|wrote to)")
RE_HANDSHAKE_FAIL = re.compile(r"Handshake failed")
RE_DA_FAIL = re.compile(r"Failed to upload da|No valid da loader|Couldn't load da")
RE_RESET = re.compile(r"Reset command was sent")
RE_WAIT = re.compile(r"Waiting for PreLoader|Waiting for BootRom|VCOM")
RE_POWEROFF = re.compile(r"Power off the phone")
# 引擎失败只打日志、退出码仍为 0，必须由解析器判失败，否则界面显示成"完成"。
# 各命令的失败串：
#   w <名>      Failed to write <file> to sector N ...
#   wo <地址>   Failed to write <file> to offset 0x...
#   r/rs/ro     Failed to dump sector/offset ...
#   e/es/ess    Failed to format sector ... / Error on format
RE_PART_MISSING = re.compile(r"Couldn't detect partition")
RE_FAILED = re.compile(
    r"Failed to write .* to (?:sector|offset)|Failed to write data"
    r"|Failed to dump (?:sector|offset)|Failed to format|Error on format")
RE_ERROR = re.compile(r"\[LIB\]: (.+)$")

_PROGRESS_WORDS = ("upload", "stage 2", "dump", "writ", "read", "eras", "wrot")

_DEVICE_FIELDS = ("chip", "hwcode", "hwsub", "mode", "hwver", "swver",
                  "sbc", "daa", "disk", "target", "model")

_HW_FIELDS = (
    (RE_HWCODE, "hwcode"),
    (RE_HWSUB, "hwsub"),
    (RE_HWVER, "hwver"),
    (RE_SWVER, "swver"),
    (RE_SBC, "sbc"),
    (RE_DAA, "daa"),
    (RE_TARGETCFG, "target"),
)


def clean(text):
    """去掉 ANSI 颜色码和控制字符。"""
    return RE_CTRL.sub("", ANSI_RE.sub("", text))


def _device_event(field, value):
    return {"type": "device", "field": field, "value": value}


# 步骤模板：mtkclient 通用流程
_CONN_STEPS = [
    ("handshake", "建立握手", "正在和 preloader/bootrom 通信"),
    ("target", "读取芯片信息", "识别 CPU 型号、硬件代码"),
    ("da1", "上传 DA1", "把第一段下载代理送进芯片内存"),
    ("da2", "上传 DA2", "加载第二段下载代理"),
    ("sla", "安全校验", "SLA / DAA 校验"),
    ("gpt", "读取分区表", "拿到整机分区布局"),
]
_OP_STEP = {
    "read": ("读取分区", "把分区内容读出并写入文件"),
    "write": ("写入分区", "把镜像写进手机，切勿断电"),
    "erase": ("擦除分区", "清除指定分区内容"),
    "reset": ("重启设备", "让手机重新启动"),
}
OP_STEPS = {
    "connect": _CONN_STEPS,
    **{
        kind: _CONN_STEPS[:-1] + [("op", title, hint)]
        for kind, (title, hint) in _OP_STEP.items()
    },
}


class Step(object):
    __slots__ = ("key", "title", "hint", "status", "detail")

    def __init__(self, key, title, hint):
        self.key = key
        self.title = title
        self.hint = hint
        self.status = "pending"   # pending / running / ok / fail / warn
        self.detail = ""

    def __repr__(self):
        return "<%s %s>" % (self.key, self.status)


# 标记：命中规则但不产生事件（例如重复出现的分区行）。
_HANDLED = object()


class Session(object):
    """一次操作的解析状态。"""

    def __init__(self, kind="connect"):
        self.kind = kind
        self.device = {field: "" for field in _DEVICE_FIELDS}
        templates = OP_STEPS.get(kind, _CONN_STEPS)
        self.steps = [Step(key, title, hint) for key, title, hint in templates]
        self.step_map = {step.key: step for step in self.steps}
        self.progress = 0
        self.percent = 0
        self.partitions = []
        self.partition_meta = {}
        self.partition_sizes = {}
        self.total_sectors = 0
        self.disk_size = 0
        self.sector_size = 0
        self._part_seen = set()
        self.partition_count = 0
        self.errors = []
        self.warnings = []
        self.raw_lines = deque(maxlen=MAX_RAW_LINES)
        self.current_step = None
        self.finished_ok = False
        self.failed = False
        self._buf = ""
        if self.steps:
            self.steps[0].status = "running"
            self.current_step = self.steps[0].key

    # ---------- 步骤维护
    def _step(self, key):
        return self.step_map.get(key)

    def _set(self, key, status, detail=None):
        step = self._step(key)
        if step is None:
            return
        step.status = status
        if detail is not None:
            step.detail = detail
        if status == "running":
            self.current_step = key

    def _advance_to(self, key):
        """把 key 之前仍是 running/pending 的步骤标 ok（顺序推进）。"""
        for step in self.steps:
            if step.key == key:
                self._set(key, "running")
                return
            if step.status in ("running", "pending"):
                step.status = "ok"

    def _op_key(self):
        """本操作真正的收尾步骤 key（read/write/erase/reset/op）。"""
        return self.steps[-1].key

    def begin_command(self):
        """新命令开始：清掉上一条命令的失败结论与分区表。

        server 会话复用同一个解析器。failed/errors/warnings 是"本次命令"的结论，
        不清会把上一次的失败带进下一条命令的收尾判断。

        分区表同样是"本次 printgpt 的输出"：不清则 GPT 重建后再读一次会得到
        「旧表 ∪ 新表」，旧分区的偏移/大小仍被容量校验、按名擦除的扇区数使用。
        设备信息（芯片/型号/扇区大小）是整机属性，跨命令保留。
        """
        self.failed = False
        self.errors = []
        self.warnings = []
        self.partitions = []
        self.partition_meta = {}
        self.partition_sizes = {}
        self._part_seen = set()
        self.partition_count = 0

    # ---------- 主入口
    def feed(self, chunk):
        """喂入一段原始文本（可能被截断），返回本次解析出的事件列表。"""
        text = self._buf + clean(chunk).replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")
        self._buf = lines.pop()
        events = []
        for line in lines:
            event = self._line(line)
            if event is not None:
                events.append(event)
        return events

    def _line(self, line):
        raw = line.rstrip()
        if not raw.strip():
            return None
        self.raw_lines.append(raw)
        text = raw.strip()
        for handler in (self._progress, self._waiting, self._handshake,
                        self._identity, self._da, self._gpt, self._io,
                        self._failure):
            result = handler(text)
            if result is _HANDLED:
                return None
            if result is not None:
                return result
        return None

    # ---------- 单行规则
    def _progress(self, text):
        m = PCT_RE.search(text)
        if not m:
            return None
        try:
            pct = int(m.group(1))
        except Exception:
            return None
        lower = text.lower()
        # 行里有 "N.N%" 还不够，必须是传输类进度行，避免无关百分比驱动进度条。
        if not any(word in lower for word in _PROGRESS_WORDS):
            return None
        if pct > self.progress:
            self.progress = pct
        self.percent = self.progress
        return {"type": "progress", "value": pct}

    def _waiting(self, text):
        if RE_WAIT.search(text) or RE_POWEROFF.search(text):
            self._set("handshake", "running", "等待手机进入 preloader/bootrom…")
            if "手机还没进入下载模式" not in self.warnings:
                self.warnings.append("手机还没进入下载模式：请关机后插线，端口只存在数秒")
            return {"type": "waiting"}
        return None

    def _handshake(self, text):
        if RE_DEVICE.search(text):
            self._set("handshake", "ok", "设备已响应")
            return {"type": "step", "key": "handshake", "status": "ok"}
        if RE_HANDSHAKE_FAIL.search(text):
            self._set("handshake", "warn", "握手重试中")
            if "握手失败" not in self.warnings:
                self.warnings.append("握手失败：确认已关机插好线，端口稍纵即逝")
            return {"type": "warn", "text": "握手重试中"}
        return None

    def _identity(self, text):
        m = RE_MODE.search(text)
        if m:
            self.device["mode"] = m.group(1)
            return _device_event("mode", m.group(1))

        m = RE_CPU.search(text)
        if m:
            chip = m.group(1).strip()
            self.device["chip"] = chip
            self._advance_to("target")
            self._set("target", "ok", chip)
            return _device_event("chip", chip)

        m = RE_MODEL.search(text)
        if m:
            model = m.group(1).strip()
            self.device["model"] = model
            return _device_event("model", model)

        for pattern, field in _HW_FIELDS:
            m = pattern.search(text)
            if m:
                self.device[field] = m.group(1)
                return _device_event(field, m.group(1))
        return None

    def _da(self, text):
        if RE_DA1.search(text):
            self._advance_to("da1")
            self._set("da1", "running", "上传中…")
            return {"type": "step", "key": "da1", "status": "running"}
        if RE_DA1OK.search(text):
            self._set("da1", "ok", "DA1 已运行")
            return {"type": "step", "key": "da1", "status": "ok"}
        if RE_DA2.search(text):
            self._advance_to("da2")
            self._set("da2", "running", "上传中…")
            self.progress = 0
            return {"type": "step", "key": "da2", "status": "running"}
        if RE_DA2OK.search(text):
            self._set("da2", "ok", "DA2 已加载")
            self.progress = 100
            return {"type": "step", "key": "da2", "status": "ok"}
        if RE_SLA_FAIL.search(text):
            self.failed = True
            self._set("sla", "fail", "校验失败")
            self.errors.append("SLA 校验失败")
            return {"type": "error", "text": "SLA 校验失败"}
        if RE_SLA_OK.search(text):
            self._set("sla", "ok", "校验通过")
            return {"type": "step", "key": "sla", "status": "ok"}
        return None

    def _gpt(self, text):
        if RE_GPT.search(text):
            self._advance_to("gpt")
            self._set("gpt", "running", "解析中…")
            return {"type": "step", "key": "gpt", "status": "running"}

        m = RE_DISK.search(text)
        if m:
            self.device["disk"] = m.group(1)
            try:
                self.disk_size = int(m.group(1), 16)
            except Exception:
                pass
            total = RE_TOTAL.search(text)
            if total:
                try:
                    self.total_sectors = int(total.group(1), 16)
                    if self.total_sectors:
                        self.sector_size = self.disk_size // self.total_sectors
                except Exception:
                    pass
            return _device_event("disk", m.group(1))

        m = RE_PART.match(text)
        if m:
            name = m.group(1)
            if name in self._part_seen:
                return _HANDLED
            self._part_seen.add(name)
            self.partition_count += 1
            try:
                size = int(m.group(3), 16)
            except Exception:
                size = 0
            self.partition_sizes[name] = size
            offset = int(m.group(2), 16)
            part_type = m.group(6) or ""
            self.partition_meta[name] = {
                "name": name,
                "offset": offset,
                "size": size,
                "flags": int(m.group(4), 16) if m.group(4) else 0,
                "uuid": m.group(5) or "",
                "type": part_type,
            }
            if len(self.partitions) < 512:
                self.partitions.append(name)
            self._set("gpt", "running", "已解析 %d 个分区" % self.partition_count)
            # 事件带上 offset/size/type：界面靠它流式填表，也靠它拿到分区大小
            # （按名擦除的扇区数要用）。
            return {"type": "partition", "name": name,
                    "count": self.partition_count,
                    "offset": offset, "size": size, "part_type": part_type}
        return None

    def _io(self, text):
        m = RE_DUMP.search(text)
        if m:
            key = self._op_key()
            self._advance_to(key)
            self._set(key, "running", "已写出 %s" % m.group(3)[-40:])
            return {"type": "read", "file": m.group(3)}

        if RE_SAVED.search(text):
            self._set(self._op_key(), "running", text[:60])
            return {"type": "saved", "text": text[:60]}

        if RE_RESET.search(text):
            key = self._op_key()
            self._set(key, "ok", "已发送重启命令")
            return {"type": "step", "key": key, "status": "ok"}
        return None

    def _failure(self, text):
        if RE_PART_MISSING.search(text) or RE_FAILED.search(text):
            self.failed = True
            message = text.strip()
            if len(message) > 120:
                message = message[:117] + "..."
            self.errors.append(message)
            self._set(self._op_key(), "fail", message)
            return {"type": "error", "text": message}

        if RE_DA_FAIL.search(text):
            self.failed = True
            self._set("da1", "fail", "DA 加载失败")
            self.errors.append("DA 加载失败：DA 文件不匹配或端口已断开")
            return {"type": "error", "text": "DA 加载失败"}

        m = RE_ERROR.search(text)
        if m:
            message = m.group(1).strip()
            if message and "Timed out" not in message:
                self.warnings.append(message)
            return {"type": "warn", "text": message}
        return None

    # ---------- 收尾
    def finish(self, rc, timed_out=False):
        """根据退出码整理步骤状态。"""
        if timed_out:
            if self.current_step:
                self._set(self.current_step, "fail", "超时被终止")
            self.failed = True
            return
        if rc != 0:
            if self.current_step:
                self._set(self.current_step, "fail", "异常退出 (exit %s)" % rc)
            self.failed = True
            return
        for step in self.steps:
            if step.status in ("running", "pending"):
                step.status = "ok"
        self.finished_ok = True

    # ---------- 展示用
    def step_rows(self):
        return [{"key": step.key, "title": step.title, "hint": step.hint,
                 "status": step.status, "detail": step.detail}
                for step in self.steps]

    def summary(self):
        device = self.device
        parts = []
        if device.get("chip"):
            parts.append(device["chip"])
        if device.get("hwcode"):
            parts.append("HW " + device["hwcode"])
        if device.get("mode"):
            parts.append(device["mode"] + " 模式")
        return " · ".join(parts)


__all__ = ["Step", "Session", "OP_STEPS", "clean"]
