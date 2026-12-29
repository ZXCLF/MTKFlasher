# AGENTS.md

MTK 设备刷机/备份/救砖 GUI（PySide6 + Fluent）。界面层在 `ui/`，设备引擎是
vendored 的 `mtkclient/`。用户可见文档见 `README.md`，这里只写容易踩坑的部分。

## 验证

没有 linter / 类型检查 / CI，唯一的验证是 pytest 与 `--selftest`：

```bash
.venv/bin/python -m pytest          # 全量，约 5 秒（当前 337 passed / 14 skipped）
.venv/bin/python main.py --selftest # 无界面冒烟：解析器断言 + 打印设备/分区/步骤
```

- `uv run pytest` 在只读 uv 缓存（`~/.cache/uv`）的环境下会因 "Could not acquire lock"
  失败；已有 `.venv` 时直接用 `.venv/bin/python`，需要重建环境才用 `uv sync --group dev`。
- 跑单个文件/单个用例：`.venv/bin/python -m pytest tests/test_gpt_geometry.py -k 关键字`。
- 改完务必同时跑 selftest：它校验 `ui/session.py` 的解析结果，是 GUI 与引擎之间唯一的契约检查。
- 集成用例靠环境变量开启，未设置时自动跳过：`MTKFLASHER_PKG`（含 scatter 与镜像的
  固件包目录）、`MTKFLASHER_LK`（真实 `lk.img`）。不要给它们写死默认路径。
- Qt 测试一律 offscreen：`tests/conftest.py` 在任何 PySide6 导入前设置
  `QT_QPA_PLATFORM=offscreen`。新增测试文件若导入 PySide6，必须 `pytest.importorskip("PySide6")`。
- `pytest` 的 `pythonpath = ["."]` 让顶层包（`ui`、`mtk_gpt`）可导入，所以测试从
  项目根目录跑，不要装成包。

## GUI ↔ 引擎协议（改动最易踩坏的地方）

GUI 不直接调 mtkclient 的 API，而是起 `mtk.py server` 子进程并复用一次 DA 会话：

- `ui/worker.py:MtkServerSession` 通过 stdin 每行写一个 JSON 对象
  `{"id": <int>, "args": [...]}`；引擎在 stdout 用 `@@MTKFLASH@@` 开头的 JSON 行
  回报控制消息（`ready` / `fatal` / `storage` / `begin` / `error` / `end`），其余
  文本都是日志。`end` 带 `id` 与 `rc`，是每条命令的输出边界；命令内异常走 `error`。
  收尾必须 `_flush_buffer()`，否则进程退出时未收完的日志行会丢。
- 该协议实现在 `mtkclient/Library/da_server.py`（`DaServerProtocol`），由
  `mtkclient/Library/mtk_main.py` 的 `cmd == "server"` 分支调用，属于本仓库对上游的
  本地改动（上游没有）。两侧 JSON 格式必须一致，`tests/test_worker.py` 与
  `tests/test_server_protocol.py` 分别覆盖 worker 侧和引擎侧。
- 引擎写失败常只打日志、退出码仍为 0（如 `da_write` 找不到分区）。失败判定靠
  `ui/session.py` 的 `RE_PART_MISSING` / `RE_WRITE_FAILED`，不要只信 returncode。
- super 合成走另一套本地协议：`oplus_super_packer.py` 在 stdout 输出
  `@@SUPER@@<percent>\t<text>`（`-1` 为不确定进度），`SuperPackerWorker` 解析成
  `progress` 信号并过滤掉这些行，`SuperPage` 驱动主窗口的全局进度条。两侧前缀
  必须一致。
- 危险分区只有一处来源：`ui/backup.py:danger_reason()`。写/擦路径都必须经过它，
  不要在各页面另建名单（历史上就是漏了这个导致 nvram/persist 走了普通确认）。
- LK 修补落盘前有三条强制风险确认（`LkPage._ack_checkboxes()`，含"当前手机处于解锁
  状态"）。`_patch()` 的门控与 `btn_patch` 的可用性都走 `_all_acknowledged()`；新增
  写入入口必须复用同一判断，不要在别处复制一份。换镜像、修补成功后确认会自动清空，
  这是有意为之。

## 进程与打包

- 冻结（PyInstaller onedir）时程序以 `MTKFlasher.exe --mtk <args>` 重启自身来跑引擎
  子进程；`main.py` 必须在**最开头**分流 `--mtk` 和 `--super`，否则会再起一个 GUI。
  Super 页的 packer 优先用 `_internal/python`，缺失时回退 `--super` 走 `runpy`。
- 打包只用 onedir（onefile 会让每个引擎子进程重新解压整个包）。`data/` 永远不进包，
  由 `ui/config.ensure_dirs()` 在首次运行时创建在 exe 旁。
- 新增被动态导入/子进程调用的包，要同时加进 `MTKFlasher.spec` 的 `hiddenimports`
  （`lk_patch` 曾因漏加导致打出的 exe 启动即失败）。
- 所有路径常量集中在 `ui/config.py`，区分 `ROOT`（数据）与 `RES`（只读资源，
  冻结下为 `_MEIPASS`/`_internal`）。DA/Auth 靠文件名扫描 `mtkclient/Loader/` 自动探测。
- `data/`、`logs/`、`build/`、`dist/` 是运行时产物，已被 gitignore；跑引擎或 GUI 后
  根目录出现的 `.state` / `hwparam.json` 同理，不要提交。

## 本地工具（纯本地，不碰设备）

这些功能不进 mtk server 会话，各自独立跑：

- `mtk_gpt/`：scatter → GPT 镜像。CLI 为 `python -m mtk_gpt {generate,patch,inspect,to-scatter,example}`；
  其中 `example` 需要 `bin/` 下的固件或 `MTK_FW_DIR`，仓库里没有该目录。
  生成物要过 `validate_layout` 的布局不变量；测试还会用 util-linux 的 `fdisk`
  交叉校验（仅认带 `util-linux` 的 `--version` 输出，BSD/busybox 的 fdisk 会跳过）。
- `lk_patch/`：vendored，上游逐字一致，只额外给 `process_file()` 加了
  `write` / `stats_out` / `out_path` 参数。修补逻辑请在上游改后重新同步，不要在此微调。
  公共面只有 `process_file` 等导出，测试直接 import 实现模块，不要为测试扩公开 API。
- `oplus_super_packer/`（无 `__init__.py`，按脚本调用，内含 lpmake 等二进制）、
  `payload_dumper/`：同样是 vendored helper，改动前先看各自 README/头部说明。
- `payload_dumper/` 的本地改动集中在 manifest/压缩流完整性、ZIP64、分区最终
  SHA256、失败/取消收尾与原子输出（`dumper.py`）、ZIP 解析（`ziputil.py`）、
  Range 原始字节校验（`http_file.py`）和 `mtio/`；回归测试见
  `tests/test_payload_dumper.py`。

## 环境

- Linux 需 udev 规则（`sudo bash install_udev_rules.sh`，需 root）；Windows 需 Zadig 把
  设备驱动换成 WinUSB，否则 libusb 打不开。编译 capstone/keystone 需要系统构建工具。
- 设备握手窗口约 0.3 秒，任何需要真机的步骤都得先让设备进入 preloader/BROM 再连接。
- 调试开关：`MTKFLASHER_EGG=1` 强制显示 Windows 彩蛋（`=0` 隐藏），
  `MTKFLASH_NONATIVE_DIALOG=1` 退回 Qt 自带文件对话框，`--no-elevate` 跳过 Windows 提权。

## 提交

- 沿用现有 Conventional Commits 风格，scope 用模块名：`fix(ui): …`、`fix(mtk_gpt): …`、
  `test: …`、`chore: …`；正文用英文，说明"为什么"和验证方式。
- 多个互不相关的改动分开提交；除非用户明确要求，不要 push。
- 涉及 `mtkclient/` 的改动要单独成提交，正文写清改了上游的哪一处（目前只有
  server 协议与 DA boot 区容量两处本地改动）。
- 升版本要同时改 `pyproject.toml` 的 `version` 与 `ui/config.py` 的 `APP_VERSION`：
  前者是打包/发布的权威值，后者供窗口标题显示（冻结后读不到 pyproject），
  `tests/test_config.py` 会校验两者一致。
