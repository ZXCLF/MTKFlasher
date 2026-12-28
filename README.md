<div align="center">
  <img src="assets/hero.svg" alt="MTKFlasher — MediaTek 设备的图形化刷机、备份与救砖工具" width="100%">
</div>

> [!WARNING]
> **刷机、写分区、擦除、重建 GPT 均有变砖与数据丢失风险。** 操作前请务必备份
> `nvram` / `nvdata` / `persist` / `seccfg` / `frp` 等关键分区。作者不对变砖、
> 数据丢失、IMEI 或校准数据丢失负责。仅用于**你自己拥有或获授权的设备**。

> [!IMPORTANT]
> **代码来源与复用声明（GPL-3.0 合规）**
> 本项目部分代码复用自 **[kazaf080726/MTK9400-Pro](https://github.com/kazaf080726/MTK9400-Pro)**（旧版 v1.0.0，GPL-3.0 许可）。复用范围集中在纯逻辑层：
>
> | 模块 | 复用的内容 |
> |---|---|
> | `ui/session.py` | mtkclient 日志解析器：`Session` 状态机、步骤/进度解析、设备与分区元数据累积、正则集合 |
> | `ui/sparse.py` | Android sparse 镜像展开：头部校验、RAW / FILL / DONT_CARE / CRC32 chunk 处理与容量上限 |
> | `ui/worker.py` | 子进程运行机制：命令构建、stdout 读取线程与队列、超时循环、进程树清理 |
> | `ui/backup.py` | 备份清单（manifest）读写、SHA256 校验、恢复计划与分区选择 |
> | `ui/rawaddr.py` | 绝对地址读写命令生成：地址校验、`--parttype` 参数、命令描述 |
> | `ui/state.py` | `AppState` 枚举与 `StateMachine` 观察者骨架 |
>
> 上述模块中的中文提示文案亦随逻辑一并沿用。MTK9400-Pro 与本项目均以 **GPL-3.0** 发布，本项目完整源码见本仓库，并保留原项目版权与许可声明。

<div align="center">
  <a href="#安装"><img alt="License: GPL v3" src="https://img.shields.io/badge/License-GPLv3-blue.svg"></a>
  <img alt="Platform" src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux-lightgrey">
  <img alt="Python" src="https://img.shields.io/badge/python-3.12%2B-blue">
</div>

## 它能做什么

把设备重启到 preloader/BROM 模式连上电脑，MTKFlasher 就能完成一台 MTK 手机的**全流程维护**：读取分区表、一键备份、按名读写擦除、重建损坏的 GPT、解包并重刷固件、合成 super.img，以及救砖。

底层基于 [bkerler/mtkclient](https://github.com/bkerler/mtkclient) 引擎，用 PySide6 + Fluent 设计封装成带安全护栏的图形界面，支持 Windows / Linux。

![MTKFlasher 设备连接页：已连接 MT6991，显示芯片、HW Code、模式等设备概览](assets/conn.png)

## 为什么是它

刷一台 MTK 设备，通常要在命令行、多个独立工具和零散教程之间来回折腾。MTKFlasher 把整条链路整合进一个图形界面，装好即用：

- **一站式，不拼工具**：分区读写、备份恢复、GPT 重建、scatter/payload 刷写、super.img 重组、exploit 救砖——过去要分别用 mtkclient 命令行、payload-dumper、mtk-gpt-tool、oplus_super_packer 等多个工具完成的活，现在一个界面全部打通。
- **外部工具已内置**：`payload_dumper`、`oplus_super_packer`（含 lpmake 等 partition tools）、GPT 生成器都 vendored 进项目，装好就能用，不必自己找版本、配环境、敲命令。
- **把多步手工流程自动化**：备份自动按"基带 / 引导链 / 一机一码"分组并生成含 SHA256 的还原点；GPT 重建自动从 scatter 算布局、还能 Patch 保留原 GUID；super 重组自动解析 `super_def.json`、处理 Virtual A/B——原本要手算偏移、手动排序的步骤都替你做掉。
- **安全护栏**：危险分区默认不勾（含 `nvram` / `persist` / `seccfg` 这类一机一码分区，单独写或擦都会弹危险确认）、擦除 / crash / 写入二次确认、镜像超过目标分区容量直接拒绝、恢复前校验 manifest / SHA256 / 大小 / 扇区 / 整盘容量 / 机型平台，不符即拒绝；磁盘 GUID 与分区起始扇区在 MTK 上常不可比或已变动，这类情况无法自动判定，会要求明确确认后才放行。

## 功能与界面

### 分区表

读取设备 GPT，列出全部分区（偏移 / 大小 / 类型），按名勾选读 / 写 / 擦除，支持搜索过滤、危险分区标记、A/B 槽检测与切换。

![分区表页：97 个分区、勾选读写擦除、激活槽检测与切换](assets/partitions.png)

### 备份 / 恢复

关键分区 + GPT + preloader 引导区备份，按"基带 / 引导链 / 一机一码"语义分组勾选，生成含每分区 SHA256 的 `manifest.json`。恢复前校验 manifest / SHA256 / 大小 / 扇区 / 整盘容量 / 机型平台，任一不符直接拒绝；镜像大于设备分区容量同样拒绝（否则引擎会静默截断）。磁盘 GUID（MTK 上实测恒为 0）与分区起始扇区不一致时无法自动判定是否原机，会要求明确确认后放行。

![备份恢复页：按基带/引导链/一机一码分组勾选，含每分区 SHA256](assets/backup.png)

### GPT 重建

从 scatter XML 纯本地计算生成 PGPT/SGPT 镜像（不连设备），用于分区表损坏后救砖；也支持分析已有 PGPT.img、Patch 重建布局但保留原 GUID。

![GPT 重建页：解析 scatter XML 生成镜像，支持 Patch 保留原 GUID](assets/gpt.png)

### 常用操作

读取 Target Config（SBC/DAA/SLA）、设备日志、Crypto Footer，Dump BootROM / Preloader，Crash Preloader，以及重启到 Bootloader / 工厂 / Meta 等多种模式（通过 DA/BROM，不依赖 adb/fastboot）。

![常用操作页：读取安全配置、Dump BootROM/Preloader、多种重启目标](assets/tools.png)

<details>
<summary><b>Super 重组</b> — 把 ColorOS/OPLUS 固件包的逻辑分区合成可刷写的 super.img</summary>

调用内置 `oplus_super_packer`（纯本地、不碰设备），按官方 `super_def.json` 布局把散落的逻辑分区镜像（system/vendor/odm/my_* 等）合成 `super.img`，支持 Virtual A/B、full OTA、my_preload / my_company 覆盖。

![Super 重组页：解析 super_def.json 布局，合成可刷写的 super.img](assets/super.png)

</details>

<details>
<summary><b>payload 解包</b> — 把 Android OTA 的 payload.bin 解成分区镜像</summary>

进程内调用 payload_dumper，把 `payload.bin`（或含它的 ZIP 整包）解成各分区镜像（system/vendor/boot/dtbo…），纯本地、不碰设备，解出的 .img 可拿去刷写。支持本地路径或 http(s) 远程 URL。

![payload 解包页：解包 payload.bin 为分区镜像，支持本地/URL](assets/payload.png)

</details>

<details>
<summary><b>LK 修补</b> — 按指令语义修补 lk.img：伪装回锁 / 去黄字 / 去写保护</summary>

> [!WARNING]
> **刷入修补后的 LK 前必须先清除数据。** 修补会改变 BL 锁定状态，TEE 无法解密旧数据——不清数据直接刷，设备会卡在解密 / 启动失败。请先在「分区表」页擦除 `userdata`（或恢复出厂），再刷 `lk`。
>
> **修补后 LK 不保证正确。** 仅在 OPPO / 一加系列实测通过，其他品牌理论上可用但未经验证。刷入前请确保有可回滚的原机 `lk` 备份。

内置 `lk_patch`用内嵌的 AArch64 迷你反汇编器，按指令语义结构动态定位修补点，不写死偏移，因此不依赖固件版本。纯本地、不碰设备，只产出 `<镜像>_patched.img`。

| 修补项 | 作用 |
|---|---|
| 伪装回锁 | 锁定状态读取 / 检查 / 写回改为返回 0，强制显示已锁定 |
| 去黄字警告 | Orange 状态分发分支改为无条件跳过 |
| 去写保护 | UFS 写保护门控与 `cbz` 分支改为立即通过 |
| bl2 安全校验 | **不受勾选控制**：镜像含 `bl2_ext` 就自动执行 |

最后一条不是可选项：它把 EL3 的校验策略改成恒返回 0，之后加载的镜像不再校验——也就是"免授权深刷"，`bl2_ext` 一改，整条信任链就不再校验。

页面分「分析（不写文件）」和「修补并保存」两步：先 dry-run 出命中表，看清要改哪几处、哪些已经改过，再落盘。刷入走「分区表」页的写入 `lk`，那里已有危险确认。

落盘前还必须逐条勾选「风险确认」，三条全部勾上「修补并保存」才可用（换镜像或完成一次修补后会重新清空，必须再确认一遍）：

- 我知道我在做什么，也明白这意味什么（可能变砖、丢数据，BL 锁定状态会改变）；
- 我知道当前手机处于解锁状态——引导加载程序解锁时（`seccfg`），Preloader 会跳过对 `bl2_ext` 分区的校验；
- 我知道修补会关闭 `bl2_ext` 安全校验（免授权深刷）——EL3 校验策略恒返回 0，之后加载的镜像不再校验。

镜像不含 `bl2_ext` 时，第三条自动标为不适用，无需勾选。

</details>

<details>
<summary><b>raw 读写</b> — 自定义绝对地址读写</summary>

GPT 损坏时按物理偏移直接读写 flash，用于救回关键数据。写入前二次确认。
</details>

底层引擎 mtkclient 还提供完整的 bootrom/preloader exploit（kamakiri / amonet / carbonara / heapbait 等）、DA 命令、RPMB / seccfg / vbmeta 等高级操作，均可通过命令行 `mtk.py` 直接调用。

## 安装

推荐使用 [uv](https://github.com/astral-sh/uv) 管理环境（自动解析并锁定依赖版本，保证可复现）。

### Windows

双击运行 `setup.bat`，脚本会自动安装 uv（若缺失）、创建 Python 3.12 虚拟环境并按 `uv.lock` 装好依赖。

### Linux

```bash
bash setup.sh
```

脚本默认使用国内镜像源加速（`NO_MIRROR=1` 可关闭）。

<details>
<summary>系统依赖（编译 capstone / keystone 可能需要）</summary>

```bash
# Debian / Ubuntu
sudo apt install -y build-essential git libusb-1.0-0-dev libxcb-cursor0
# Arch Linux
sudo pacman -S python python-pip git libusb fuse2
# Fedora
sudo dnf install python3 git libusb1 fuse-libs
```
</details>

### 手动安装（pip 回退）

```bash
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate.bat
pip install -r requirements.txt
```

### 打包成 exe（可选）

项目用 **PyInstaller onedir** 打包（不用 onefile：引擎以子进程方式跑，onefile 会让每个子进程重新解压到临时缓存）。打包配置在 `MTKFlasher.spec`。

```bash
# 装打包工具
uv sync --group dev                 # 或: pip install pyinstaller

# 打包
uv run pyinstaller MTKFlasher.spec --noconfirm --clean	# uv
pyinstaller MTKFlasher.spec --noconfirm --clean 		# pip
```

产物在 `dist/MTKFlasher/`，主程序 `MTKFlasher.exe`（Windows）或 `MTKFlasher`（Linux）。

> [!NOTE]
> **`data/` 不会被打进包里**，打包只包含只读资源（DA/Auth、payloads、helper 工具等，落在 `_internal/`）；可写的 `data/`（存备份、日志）由程序在**首次运行时自动创建在 exe 旁边**，属于用户数据，删掉也会在下次使用时重建。
>
> 此打包方式已在 **Windows 10/11 真机**验证：exe 正常启动、UAC 自动申请管理员权限、libusb 驱动路径、`data/` 落在 exe 旁均确认可用。

## 测试

项目自带一套离线单测，覆盖刷机流程里出错代价最高的纯逻辑（绝对地址计算、GPT 生成与解析、输出解析器、刷写计划、备份校验、sparse 展开、LK 指令解码、DA/Auth 自动探测与运行时路径），全部不碰设备、不碰 GUI，秒级跑完。

```bash
uv sync --group dev        # 装 pytest（dev 依赖组）
uv run pytest              # 跑全部测试
```

测试分三档，按"出错代价"排序：

| 档位 | 覆盖模块 | 重点 |
|---|---|---|
| 变砖风险 | `rawaddr`、`gpt`、`backup`、`lk_patch` | 绝对地址校验、GPT 生成与 round-trip、备份 SHA256/容量/GUID 校验、危险分区分类、AArch64 指令解码与 MTK 容器定位 |
| 核心逻辑 | `session`、`flash_plan` | mtkclient 输出解析、刷写计划与 preflight 拒绝路径 |
| 数据处理 | `sparse`、`scatter` | sparse 判定与四种 chunk 展开、错误分支 |
| 环境/配置 | `config` | DA/Auth 自动探测、`data/` 路径（源码 vs 冻结）、`ensure_dirs` |

测试用真实数据驱动：解析器跑的是实机 mtkclient 日志，刷写计划跑的是一份真实 ColorOS 深刷包，备份校验跑的是真机 `misc.bin`。

> [!NOTE]
> 部分集成测试依赖真实数据：`MTKFLASHER_PKG` 指向一份含 scatter 与镜像的固件包，`MTKFLASHER_LK` 指向一份真实 `lk.img`。未设置时相关用例自动跳过，其余测试不受影响。

## 使用

```bash
# 启动图形界面（uv 会自动使用 .venv 里锁定的环境）
uv run main.py

# 无界面自检（验证解析器，CI / 排查用，不连设备）
uv run main.py --selftest
```

Windows 下程序会自动请求管理员权限（UAC）；Linux 需先安装 udev 规则：

```bash
sudo bash install_udev_rules.sh
```

连接设备：让设备进入重启状态，在 preloader/BROM 的短暂握手窗口（约 0.3s）内点击连接。

> [!NOTE]
> 首次使用建议先做一次**完整备份**（备份 / 恢复页，勾选"关键 + 引导链 + 一机一码 + preloader 引导区"），生成带 SHA256 的还原点。

## Windows USB 驱动（COM 转 WinUSB）

Windows 下 mtkclient 通过 libusb 直接访问 MTK 的 USB 设备，这要求设备绑定 **WinUSB** 驱动。但 MTK 设备默认可能被识别成 **COM 串口**，libusb 打不开它，需要用 **Zadig** 换驱动。

> [!IMPORTANT]
> 换驱动前**先装 UsbDk**，否则 libusb 可能仍枚举不到设备。装完用 `UsbDkController -n` 确认能看到 VID `0x0E8D`（MediaTek）的设备。

1. 让设备进入 preloader/BROM 模式连上电脑。
2. 下载并运行 [Zadig](https://zadig.akeo.ie/)，勾选 **Options → List All Devices**。
3. 选中 MTK 设备（USB ID `0E8D xxxx`），右侧驱动选 **WinUSB**，点 **Install Driver**。
4. 完成后改用工具的 **USB(libusb) 模式**连接（不再是 COM 串口）。

### 串口（COM）模式的局限

项目默认走 WinUSB / USB(libusb)，COM 串口只是没条件换驱动时的后备。除了口号漂移、握手窗口（约 0.3s）更难抓、带宽低（串口 460800 波特 ≈ 46KB/s，远低于 USB 批量传输）之外，**exploit 救砖能力也受传输限制**：

| exploit（`--ptype`） | 依赖 | COM 串口可用 |
|---|---|---|
| `kamakiri` / `kamakiri2`（**默认**）/ `kamakiripl` | USB 控制传输（`ctrl_transfer` / `usb.core` / CDC） | 仅 USB |
| `amonet` / `hashimoto` | 只用绑定的读写接口，无裸 USB 调用 | 代码层面串口可用 |

底层 mtkclient 默认 payload 为 `kamakiri2`（见 `mtkclient/config/mtk_config.py`），而 kamakiri 家族靠 USB 控制传输实现内核写原语，协议上就离不开裸 USB 端点，串口的 `SerialClass` 没有对应的 CDC 控制通道。因此**要在 Windows 上做 exploit 救砖，请务必走 USB(libusb) 模式**；

串口下只有`amonet` / `hashimoto` 两条路径在代码上不依赖 USB，可显式 `--ptype amonet` / `--ptype hashimoto`指定，但实际成功率仍以真机为准。

## 架构

```text
main.py                 # 入口：GUI 启动 / --selftest 自检 / Windows 自动提权
├── ui/                 # PySide6 + Fluent 界面层
│   ├── main.py         #   主窗口、连接设置、设备概览、运行日志
│   ├── fluent.py       #   Fluent 控件适配层（明暗主题、非阻塞通知）
│   ├── worker.py       #   mtkclient 子进程会话（常驻 server，一次握手多命令）
│   └── pages/          #   分区表 / 备份 / GPT / 刷写 / payload / super / LK / 工具 各功能页
├── mtk.py              # mtkclient 引擎命令行包装（含常驻 server 模式）
├── mtkclient/          # 上游 bkerler/mtkclient 引擎（vendored）
├── mtk_gpt/            # scatter → GPT 镜像生成
├── lk_patch/           # lk.img 指令级修补
├── oplus_super_packer/ # super.img 重组（内置 lpmake 等工具）
└── payload_dumper/     # payload.bin 解包
```

## 免责声明

本项目是社区维护工具，**不是** MediaTek / OPPO / OnePlus / 小米 等厂商的官方工具，与这些公司无关联。

- 仅用于**你自己拥有或获授权的设备**的维护、备份和恢复。
- 不得用于绕过他人设备的安全机制、盗取数据或非法维修。
- 刷机有风险，操作前务必备份，使用即表示你理解并承担全部风险。

## 许可证

[GPL-3.0](LICENSE) © 基于 [bkerler/mtkclient](https://github.com/bkerler/mtkclient)

部分逻辑代码复用自 [kazaf080726/MTK9400-Pro](https://github.com/kazaf080726/MTK9400-Pro)（旧版 v1.0.0，GPL-3.0），具体模块见文首「代码来源与复用声明」。

第三方组件：Qt / PySide6（LGPLv3）、QFluentWidgets、payload-dumper、AOSP lp 工具等，详见各组件许可。
