# 实验框架架构设计

> 本文面向使用与扩展本框架的读者，描述：框架解决什么问题、核心概念、
> 组件职责、如何新增一个实验后端。阅读时间约 10 分钟。

## 1. 背景与目标

本框架管理"在 Android 设备上跑实验并采集指标"这件事。实验通常包含两部分：

- **实验业务**：具体跑什么（memstress 启动 app 压力循环、micro bench 跑一轮
  madvise 基准……），各有各的设备端逻辑与产物解析。
- **观测设施**：vmstat 采样、buddyinfo、ftrace 抓取、tasktime 进程 CPU
  统计、能耗计（ODPM）、lock_stat、logcat/crash 检测——这些对所有实验
  通用，只由"开了哪些采样项"决定。

目标：**采样设施与实验业务解耦**。新增一个实验后端时，只需写"跑什么 +
  怎么解析产物"，观测设施、设备准备、信号清理、结果归档全部复用。

## 2. 核心概念

| 概念 | 说明 |
|---|---|
| **输入配置（config）** | 用户编辑的 JSON 文件，定义实验参数与采样项。见 `config/*.json` |
| **运行时清单（run_manifest.json）** | 框架生成的实验档案：状态、起止时间、采样计数、后端结果。**程序生成，不要手改** |
| **实验后端（Experiment）** | 一个类，描述一个实验"跑什么"。注册后可通过 `backend.name` 选择 |
| **采样前端（sample）** | `sample_start` / `sample_end` 两段通用逻辑，由采样配置驱动 |

## 3. 整体流程

```
┌───────────┐    ┌───────────┐    ┌───────────┐    ┌───────────┐
│  runner   │───▶│  backend  │───▶│  sample   │───▶│  backend  │
│ (CLI/编排)│    │ .prepare  │    │  .start   │    │   .run    │
└───────────┘    └───────────┘    └───────────┘    └───────────┘
                                        │
                                        ▼
                                  ┌───────────┐
                                  │  sample   │（backend.run 结束后必然执行）
                                  │   .end    │
                                  └───────────┘
```

1. **runner** 加载输入配置，实例化后端。
2. **backend.prepare()**：预检与准备，由各后端自行实现（memstress 的
   设备准备 = 唤醒/解锁/锁频/冷却 + 包解析；其他后端可以完全不同的准备
   逻辑）。失败则实验在采样启动前中止（不浪费采样资源）。
3. **sample_start**：按采样配置启动全部观测设施（vmstat 基线、采样线程、
   trace probe、tasktime、logcat/crash 检测等）。
4. **backend.run()**：实验主循环。必须周期性检查 `stop_event`，以便任意
   时刻被打断。
5. **sample_end**：停止观测设施并推导产物（trace 拉取、tasktime 差分、
   vmstat 尾快照、能耗差分、指标推导）。**位于 finally 中，无论 run 正常
   结束、被打断还是异常，都保证执行**。

## 4. 目录结构与边界

```
.
├── src/exp_framework/
│   ├── cli.py  modes.py  scheduler.py  queue_control.py   # 核心入口：expf 命令、调度器、队列
│   ├── experiment/            # 框架核心：runner（流程编排）、config、validation、manifest（清单）、
│   │   │                      #   sampler（采样器契约）、platform（平台契约）、declared（params/outputs 声明）、
│   │   │                      #   pyplugins（单文件 Python 插件加载）、artifacts（产物索引）、monitor、session
│   │   └── samplers/          # 内置采样器（Python 类）
│   ├── transport/             # 传输层：怎么到达设备侧。adb.py / ssh.py / local.py + 契约与注册表（__init__）
│   ├── backend/               # 内置后端（memstress、frag_ab、idle…）+ packaged（外部脚本后端，如 backends/madvise_pagout）
│   ├── platform/              # 平台插件，**每个平台一个目录，平台专有代码全在里面**
│   │   ├── pixel/             #   Pixel 6：冷却/锁频（prep.py）、热模型、重打包刷 vendor_boot（boot.py、vendor_boot.py）
│   │   ├── cvd/        #   虚拟设备 CVD：拉起/停止、guest 准备、装 synthetic APK
│   │   └── linux.py           #   Linux 主机/虚拟机（ssh 或本机）：什么都不替你做，见 spec/transport.md §8
│   ├── utils/                 # 跨平台通用工具：adb、exec_proc（进程生命周期）、android_device（通用设备动作）、
│   │                          #   preferences（共享偏好 ~/.config/expf/preferences.json）、
│   │                          #   采样/解析辅助、kernel_boot_utils（通用的 boot 参数读回比较）、exp_lock（队列）
│   ├── tools/                 # 独立分析/构建/采集脚本（见下），核心不 import 它们
│   └── ui/                    # expf ui（Qt 看板）；target_logic.py（测试目标的纯逻辑，无 Qt）/ target_panel.py（传输卡片与选项对话框）
├── samplers/  backends/  platforms/   # 外部插件：目录 + 清单（docs/spec/manifest.md）或单个 .py（docs/spec/plugins.md），
│                              #   仓库根、~/.config/expf/、$EXPF_PLUGIN_DIRS 三处都认；与内置同一契约
├── config/                    # 实验配置模板（config_version: 2）
├── scripts/                   # 命令入口：与 tools/ 同名的薄壳、迁移/清理/生成脚本
├── tests/  docs/  references/
```

边界规则（一句话）：**核心不认识任何具体设备。** 凡是“这台设备怎么拉起、怎么刷、怎么冷却”的代码和它的配置字段，
放进该平台自己的目录（`platform/<名>/`）；`utils/` 里只放对所有平台都成立的东西。判断办法：
这段代码换一种设备还能原样跑吗？不能 → 属于某个平台。

**插件的统一契约**（采样器、后端、平台三种一视同仁，不管是内置 Python 类、清单型包还是单文件 Python 插件）：

- **`params`**：声明自己在 config 里接受哪些键（类型/默认值/枚举/说明/必填，与清单同一套词汇）。声明了就严格校验、
  默认值由框架合并、UI 出提示；没声明就原样透传。→ `docs/spec/manifest.md` §3、§10
- **传输**：设备侧的命令执行与传文件只经 `exp_framework.transport`，平台声明支持哪些传输、默认哪个，用户在
  `config.transport` 里按“名字加参数”选。核心不再认识 adb。→ `docs/spec/transport.md`
- **`outputs`**：声明自己往运行目录写哪些文件、各是什么角色；运行结束时框架据此写 `artifacts.json`
  （没声明者的文件照列，标 `other` 并提示）。→ `docs/spec/artifacts.md`
- **出错不静默**：Python 插件加载失败整文件回滚、重名不覆盖，原因在 stderr、校验报错和 `expf manifest check` 里都能看到。
  → `docs/spec/plugins.md`

共享偏好（编辑器命令等）在 `~/.config/expf/preferences.json`，expf CLI / UI / log_view 同读一份，分层与来源见 `docs/spec/preferences.md`。

三类东西不要混：
- **核心**（`experiment/`、`cli.py`、`scheduler.py`…）：定义契约，不知道具体平台/具体采样器。
- **插件**（`platform/*`、`backend/*`、`experiment/samplers/*`、外部包）：实现契约，自包含；字段由自己声明（`params`）。
- **工具**（`tools/*`）：一次性/按需运行的分析、构建、采集脚本。想让某个能力成为框架的一等公民，请做成采样器/后端包，
  而不是让核心去 import 工具。`python3 scripts/<名>.py` 是同名薄壳入口。

## 5. 后端接口契约

```python
class Experiment(ABC):
    name: str                       # 注册名，config 中 backend.name 选择

    def __init__(self, backend_config, global_config, serial, out_dir,
                 stop_event): ...
        # backend_config: config["config"]["backend"]["config"]（后端私有参数）
        # work_dir: out_dir/<name>/（后端产物目录，已自动创建）

    @abstractmethod
    def prepare(self) -> dict:      # 必须实现：设备准备、包解析、预检等
        # 返回写入 run_manifest.json 的字段（如 packages_resolved）

    @abstractmethod
    def run(self) -> dict:          # 必须实现；响应 stop_event
        # 返回并入 run_manifest.json 的结果字段

    def cleanup(self) -> None:      # 可选：后端特有清理钩子
```

约束只有一条：**run() 必须能在 stop_event 置位后尽快退出**（轮询型天然满足；
阻塞型需自行分片或设超时）。

### 采样器契约

采样层的每个功能是一个自包含的 `Sampler`：自己拥有配置读取、状态、启停、设备端清理与残留检查。
框架（`experiment/sample.py`）只持有注册表（`@register_sampler`）并按契约循环调用，不知道任何采样器的内部细节。
采样器有两种形态，**在 config 里写法完全一致**：

- **内置**：`experiment/samplers/` 下的 Python 类（tasktime / trace / simpleperf / lock_stat / vmstat 起止快照 / power /
  周期引擎 / logcat），处理复杂时序。
- **包**：目录 + 清单（`samplers/<名>/sampler.json`，也可放 `~/.config/expf/samplers/` 或 `EXPF_PLUGIN_DIRS`）。
  `source` 型是声明式的“读文件/跑命令 → CSV”（counters / vmstat / buddyinfo / pagetypeinfo / thermal / cpufreq / migref /
  patch_hits / drop_caches / fragmem 都是这种）；`entry` 型是运行一个程序（SIGINT 停止，产物回收）。
  规范见 [spec/manifest.md](spec/manifest.md)。包与内置同名是错误，不会静默覆盖。

**开关语义：键存在才启用，不写就是关闭**（`enabled: false` 可显式关掉一个已列出的）。默认层
`config/default_sample_config.json` 只放参数默认值、从不含 `enabled`；参数默认值的优先级是
采样器自己的声明 ＜ 默认层 ＜ 实验 config。合并结果对每个采样器显式写出 `enabled`，进 `run_manifest.json`。
唯一例外：`logcat`/crash 检测是“后端有目标包就开”（它会让实验在目标包 crash 时停止，属于实验正确性），
启用状态写进 manifest 的 `crash_detection`；实际启动的采样器清单写进 `samplers`。

类属性：`order`（启动顺序，小的先；内置 tasktime 10 → trace 20 → simpleperf 30 → lock_stat 40 → entry 型包 35 →
vmstat 起止快照 50 → power 60 → 周期源包 70 → 周期引擎 80 → logcat 90）、`config_key`（对应 `sample_config` 的键）、
`periodic`（周期源：只提供 probe，由周期引擎统一采样）、`required`（`False` = 启动失败只记录、不中止实验）。

| 方法 | 谁实现 | 出错语义 |
|---|---|---|
| `applies()` | 采样器（读自己的配置段） | — |
| `start()` | 采样器 | 可以直接抛 = 中止实验，框架先**倒序 stop 已启动的**再上抛；`required = False` 的只记录、不中止 |
| `stop()` | 采样器 | 可以直接抛，框架 `safe_call` 隔离，错误进 `sess.errors` → 回合摘要 `errors` |
| `finalize()`（可选） | 采样器 | 所有采样器 stop 之后的主机端后处理（慢操作放这里，不拉长其他采样器的采集窗口） |
| `cleanup_remote(serial)` / `residuals(serial)`（类方法，可选） | 采样器 | 设备端残留清理/检查，不依赖实例，信号路径也会调；逐个隔离 |

停止顺序 = 启动顺序的逆序；`finalize` 在全部 stop 之后按启动顺序执行。作者不需要写任何
防御性 try/except——契约是"你可以直接抛，框架负责隔离"。

新增一个采样器 = 新增一个模块并 `@register_sampler`，不需要改框架文件。

## 6. 设备权限（root / su / sudo 自动选择）

框架不要求配置或传参指定 `use_su`。每种传输在 runner 启动时（`transport.ensure_privilege(serial)`）探测一次特权模式并记在
该设备的传输实例上；之后 `transport.shell_root(serial, cmd)` 按探测结果执行。**没探测就调用会显式报错**，不会悄悄降级。

- **adb**：① `adb shell id` 已是 uid=0 → 直接；② `adb root`（等设备重连后验证 uid=0）→ 直接；③ `su -c id` 可用 → su 模式
  （`adb shell su -c ...`，写 sysfs 时自动使用交互 TTY 兼容部分设备）；④ 全部失败 → 抛错拒绝启动实验（早停）。
- **ssh / local**：uid 0 → 直接；否则 `sudo -n`；ssh 还可以用 `password_file` 的密码经标准输入交给 `sudo -S`。

普通命令（am/pm/dumpsys/input，shell 身份即可）走 `transport.shell(...)`，不受影响。传输的细节见 [spec/transport.md](spec/transport.md)。

## 7. 输入配置示例（config_version 2）

```json
{
  "config_version": 2,
  "config": {
    "exp_ctx": {"exp_name": "my_exp", "platform": "pixel"},
    "backend": {
      "name": "memstress",
      "config": {
        "packages": ["com.tencent.mm", "com.sankuai.meituan"],
        "max_cycles": 120,
        "burst_size": 4,
        "hold_ms": 15,
        "seed": 20260617
      }
    },
    "platform": {"cooldown": false},
    "sysctl_nodes": [
      {"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60"}
    ]
  },
  "sample_config": {
    "cycle_sample": {"interval_s": 60},
    "vmstat": {"keys": ["anon_fault_alloc", "swpin", "swpout"]},
    "buddyinfo": {"interval_s": 5},
    "trace": {"captures": [{"name": "main", "buffer_kb": 16384,
                            "events": ["vmscan:mm_vmscan_reclaim_pages"]}]},
    "tasktime": {"procs": ["kswapd0"]},
    "power": {}
  }
}
```

要点：

- `config_version: 2` 必填；`exp_ctx.platform` 是**平台身份的唯一来源**（必填，已注册的平台名），
  `config.platform` 只放该平台自身的扁平设置。旧字段（`exp_ctx.domain`、`platform: {name, config}`、
  `cycle_sample.probes`、没有 `config_version`）一律报错并提示 `scripts/migrate_sample_config.py`，不保留兼容代码。
- `sample_config` 里**只列要开的**；没列的（这里的 simpleperf、lock_stat、cpufreq、thermal…）就是关闭。
  列出但没写参数的（`"power": {}`）取默认。未知键、拼写错误、参数类型不对都在入队前被 `validate_config` 拒绝。
- 不跑实验就能核对：`expf validate`（离线，打印它实际会做什么）、`expf check`（设备只读）。

## 8. 如何新增一个实验后端

**不想写 Python（只是要跑一个脚本）**：做一个包 `backends/<名>/`，放一个 `run.sh` 加空的 `backend.json`，
config 里写 `"backend": {"name": "<名>"}` 即可；退出码非 0 = 实验失败，Ctrl-C 发 SIGINT，产物写进 `$EXPF_OUT`
自动回收。可选 `prepare` / `cleanup` 钩子与 `params`。规范见 [spec/manifest.md](spec/manifest.md) §6，
检查用 `expf manifest check`。

**现成的完整例子**：`backends/madvise_pagout/`（host 模式 + `prepare` / `cleanup` 钩子 + 设备侧脚本）。
它把“编译/推送/停 framework/设 zram 这些会污染采样窗口的事”放在 `prepare`，`entry` 只在采样窗内跑负载；
参数用清单里的 `flag` 映射到脚本命令行，`requires_os: ["android"]` 让 linux 目标在校验阶段就被拒绝。

**需要 Python（复杂业务逻辑）**——以 `my_bench` 为例：

1. **新建 `src/exp_framework/backend/my_bench.py`**：

```python
from exp_framework.experiment.experiment import Experiment, register

@register("my_bench")
class MyBench(Experiment):
    requires_os = ("android",)      # 只对安卓目标有意义时才写

    def prepare(self):
        # 设备准备（唤醒/解锁）+ 负载构建/推送/参数校验。冷却/锁频是 Pixel 平台的事
        # （platform/pixel/prep.py，由 config.platform 开关），后端不直接碰。
        from exp_framework.utils.android_device import unlock_and_stay_awake
        unlock_and_stay_awake(self.serial, retries=3, retry_sleep_s=2,
                              stop_event=self.stop_event)
        return {}

    def run(self):
        rounds = 0
        while not self.stop_event.is_set():
            # ... 跑一轮负载（adb shell），结果写 self.work_dir
            rounds += 1
        return {"rounds": rounds, "results": ...}   # 并入 run_manifest.json
```

2. **新建 `config/my_bench_config.json`**：定义 `backend.config` 参数
   与需要的 `sample_config` 采样项；别忘了 `config_version: 2` 与
   `exp_ctx.platform`。

3. **运行**：

```bash
expf enqueue --config config/my_bench_config.json --serial <serial>
```

采样、设备准备、Ctrl-C 打断、清理、归档全部自动获得。新后端需要关心的
只有三件事：backend.config 参数、run() 的业务逻辑、run() 对 stop_event
的响应。

## 9. 优雅退出模型

- **Ctrl-C / SIGTERM**：置位 stop_event，同时启动设备清理线程（trace probe
  停止、tasktime 终止）。`backend.run()` 检测到 stop_event 后尽快返回；
  `sample_end` 在 finally 中必然执行，最后进程以退出码 130 结束。
- **`expf cancel <exp_id>`**（另一进程请求）：对运行中的 runner 发 SIGTERM，
  走与 Ctrl-C 完全相同的收尾路径。
- **异常路径**：run 中途抛异常时，`sample_end` 依然执行（采样产物不丢），
  随后先停设备端遗留、再统一收尾放锁，异常继续上抛。

### 出错语义：按"是否已申请资源"划分

runner 生命周期分两段（见 `experiment/runner.py` 模块文档）：

- **无锁阶段**（peek 队首 → 读配置 → 形状校验）：没有申请任何资源，出错就
  快速返回。配置类错误拒绝该队列项（`config_invalid`），不占设备。同一份
  校验（`experiment/validation.py`）也在入队时执行，非法配置不入队。
- **认领锁之后**：认领与 `try` 之间只有不会抛的赋值，之后的任何出错都落在同一个
  try/finally，`_close_session` 是锁的唯一出口，保证一定放锁。

## 10. 术语对照

| 旧叫法（已弃用） | 新叫法 | 含义 |
|---|---|---|
| manifest（输入） | **config** | 用户编辑的实验配置 |
| run_manifest.json（输出） | **run_manifest.json** | 运行时生成的实验档案 |
| backend | **experiment 后端 / Experiment** | 描述"跑什么"的类 |
| sample_config | **sample_config** | 采样项配置（含义不变） |

## 11. 队列与调度（v2）

实验不直接启动，而是入队后由调度器按设备串行执行：

| 组件 | 文件 | 职责 |
|---|---|---|
| exp_lock | `utils/exp_lock.py` | cursor 读写（纯状态，flock 原子） |
| RunSession | `experiment/session.py` | 一次 run 的会话与 outcome |
| RunMonitor | `experiment/monitor.py` | 存活心跳 + 进展看门狗 |
| Scheduler | `scheduler.py` | 唯一 spawn runner 者，自愈 |
| CLI / GUI | `cli.py` / `ui/` | 入队与只读看板 |

详见 [queue/state-machine.md](queue/state-machine.md)、
[queue/protocol.md](queue/protocol.md)、[queue/scheduler.md](queue/scheduler.md)、
[cli.md](cli.md)。
