# Android THP 16KB Fallback Reproduction Experiment

This project runs a real-world Android app launch/background workload to compare a **16KB THP enabled** run against a **4 KB baseline with 16KB THP disabled**. It measures how often the kernel falls back from anonymous 16KB hugepages to 4KB pages.

The main output is `summary.md`, which reports:

- Number of successful 16KB anonymous hugepage allocations
- Number of fallbacks to 4KB pages
- Fallback ratio
- Memory allocation stall and compaction event counts

## What you need

- An Android device connected via adb, **with root** (`adb root`-able or `su`; the framework probes this itself — see [docs/architecture.md](docs/architecture.md) §6 — and refuses to start if neither works)
- Python 3.10 or newer
- A kernel that exposes both of these paths:
  - `/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled`
  - `/sys/kernel/mm/transparent_hugepage/hugepages-16kB/stats`
- Some apps installed on the device that you want to test

## Python environment

```bash
python3 -m pip install -e .      # installs the `expf` command (src layout)
# or: python3 -m pip install -r requirements.txt  and prefix commands with PYTHONPATH=src
```

## Reproduction Commands

Replace `<SERIAL>` with your device's adb serial from `adb devices`. Experiments go through a
per-device queue (one run per device at a time); `expf enqueue` adds one and makes sure the scheduler is running.

Check what a config will do **before** touching the device — both are safe:

```bash
expf validate config/default_memstress_manifest.json                    # offline: what this config will do
expf check    config/default_memstress_manifest.json --serial <SERIAL>  # device, read-only
```

### 1) 4 KB baseline (16KB THP disabled) and 2) 16 KB THP run

The THP mode is part of the config (`sysctl_nodes` / `boot_params`), applied and read back by the framework
at the start of every run — you no longer set it by hand. Use the matching pair of templates, one run each (do not interleave):

```bash
expf enqueue --serial <SERIAL> --config config/baseline_4k_nokcompressd.json  --out-base ./output
expf enqueue --serial <SERIAL> --config config/baseline_16k_nokcompressd.json --out-base ./output
expf list --serial <SERIAL>          # queue state
```

`expf apply <config> --serial <SERIAL>` sets the same `sysctl_nodes` without running anything (refused while an
experiment is running there). **It's not suggested to change the random seed** in the memstress config.

## How to adapt it to your own device

### Replace the package list

```bash
adb shell pm list packages | sed 's/package://' > my_packages.txt
```

Then edit `config.backend.config.packages` in a copy of `config/default_memstress_manifest.json`.

### Change a parameter

Copy a template from `config/`, edit it, run `expf validate` on it, then `expf enqueue`. Configs use
`config_version: 2` (see "配置格式" below); an old-format config must be migrated first with
`python3 scripts/migrate_sample_config.py <path> --write`.

### Memstress parameters (`config.backend.config`)

Defaults are what the backend uses when a key is absent (see `backend/memstress.py`).

| Field | Meaning |
|---|---|
| `packages` | The list of package names that the workload will launch. The most common field to change for your own device. |
| `max_cycles` | Total number of memstress cycles; each cycle launches a burst of apps. Default 50 (the shipped template sets 120). |
| `burst_size` | How many apps to launch in each cycle. Default 4. |
| `hold_ms` | How long, in milliseconds, each app stays in the foreground. Default 15. |
| `launch_gap_ms` | Delay in milliseconds between app launches within the same cycle. Default 15. |
| `cycle_sleep_ms` | Delay in milliseconds between the end of one cycle and the start of the next. Default 1000. |
| `seed` | Random seed for shuffling the app order; fixing it makes the run reproducible. If absent/null apps launch sequentially instead. |
| `mode` | `launch_only` (default) launches and holds apps. `interactive` adds a touch step. |

What gets sampled is chosen in `sample_config` (a sampler is on **only if its key is present**), e.g.
`"vmstat": {"interval_s": 10}`, `"buddyinfo": {"interval_s": 5}`, `"power": {}`. `expf validate` lists what is enabled and with which parameters.

## What output you will get

`--out-base <base>` 只指定基础目录，实际运行目录自动为 `<base>/<exp_id>`（exp_id = `<exp_name>_<时间戳>`，秒级唯一，exp_name 取配置 `exp_ctx.exp_name`，缺省用 `--exp-name`）。每次运行生成独立子目录，历史不覆盖。

Each run dir will contain:

- `raw_samples.csv`: raw cumulative kernel counter values
- `derived.csv`: per-window deltas and the fallback ratio
- `summary.md`: the final summary report
- `run_manifest.json`: the complete parameters and runtime record of this run
- `artifacts.json`: index of every file in the run directory (role + producer), written last; see [docs/spec/artifacts.md](docs/spec/artifacts.md)
- `vmstat_start.json` / `vmstat_end.json`: snapshots of `/proc/vmstat` at the start and end of the experiment
- `memstress/cycle_log.jsonl`: which apps were launched in each cycle

## Metric explanations

`summary.md` contains these metrics:

| Metric | Meaning |
|---|---|
| **anon_alloc** | Total number of successful 16KB anonymous hugepage allocations during the experiment. |
| **anon_fallback** | Total number of 16KB anonymous hugepage allocations that failed and fell back to 4KB pages. |
| **fallback_ratio** | Fallback ratio: `anon_fallback / (anon_alloc + anon_fallback)`. A higher value means large-page allocations are more likely to fail. |
| **alloc_stall** | Total number of times memory allocation stalled because of memory pressure (`allocstall_normal + allocstall_movable`). |
| **compact_stall** | Total number of times memory allocation triggered synchronous compaction to free large contiguous blocks. |

For the 4 KB baseline run, `fallback_ratio` may stay at zero or otherwise be less informative, because 16KB THP is disabled. The baseline run is still useful for comparing the workload path, `alloc_stall`, and `compact_stall` against the 16KB THP run.


## Running on Cuttlefish (CVD): 16 KB baseline vs aggressive

Cuttlefish（CVD，AOSP 的虚拟 Android 设备）复用同一套 memstress 压力（`case=memstress`），设备改由框架自动拉起（`platform=cvd`）。启动 runner 时会自动完成：launch_cvd / adb proxy / adb root / 等 boot / 预检 run_dir+userdata / insmod zram / 安装 60 个 synthetic APK，然后才开始采样。

两个现成模板（cvd 的路径、端口、镜像目录已按本机填好；换机器需改 `config.platform`，它是平台自身的扁平设置，见 `config/cvd_16k_baseline.json`）：

- `config/cvd_16k_baseline.json`：`kfragd_enabled=0`
- `config/cvd_16k_aggressive.json`：`kfragd_enabled=1`

两者唯一差异就是这个 sysctl knob 和 `exp_name`。请分别独立跑（先 baseline、再 aggressive），不要交替。

先让 `exp_framework` 包可被 python 导入（任选一种，首次执行一次）：

```bash
python3 -m pip install -e .        # 方式一：安装本仓库（src 布局）
# 或方式二：给下面的命令加 PYTHONPATH=src 前缀
```

```bash
expf enqueue --serial 127.0.0.1:16532 \
  --config config/cvd_16k_baseline.json \
  --out-base ./output
# aggressive：把 --config 换成 config/cvd_16k_aggressive.json
```

前置条件与注意：

- CVD 实例（B profile，端口 16532）可以被 launch；已经在跑则直接复用。
- 同一个串口同时只允许一个实验：框架用设备锁（`exp_lock`）串行化，重复启动会被拒绝，不会并行互踩。
- 默认跑完保活 CVD（`config.platform.stop_on_exit=false`）；要跑完自动停机就把它改成 `true`。
- 产物与 pixel 一致（`summary.md` / `derived.csv` / `run_manifest.json`），另多出 `cvd.log`、`pre_snapshot.txt`、`state/restart_ledger.tsv`，记录设备拉起与 zram/装包证据。


## 配置格式（config_version 2）与不跑实验的模式

采样器默认**关闭**：`sample_config` 里**写了键才启用**，不写就是关闭；参数默认值来自采样器自己的声明
（`config/default_sample_config.json` 只放参数默认值，从不决定开关）。平台身份只有 `config.exp_ctx.platform`
这一个来源。

```jsonc
{
  "config_version": 2,
  "config": {
    "exp_ctx": {"exp_name": "my_exp", "platform": "pixel"},
    "backend": {"name": "memstress", "config": {"packages": ["com.example"]}},
    "platform": {"cooldown": false},                   // 平台自身的扁平设置
    "sysctl_nodes": [{"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60"}]
  },
  "sample_config": {
    "vmstat": {},                                      // 键存在 = 启用，参数取默认
    "buddyinfo": {"interval_s": 5},
    "power": {}
  }
}
```

旧格式配置（含 repo 之外的个人模板）必须先迁移，否则 `expf enqueue` 会拒绝并提示：

```bash
python3 scripts/migrate_sample_config.py <路径...> --write   # 内置逐文件语义等价核对，任何一个不等价则整体不写盘
```

采样器与后端是**自包含的包**（目录 + 清单），内置的是 Python 类，外部的放 `samplers/<名>/sampler.json`、
`backends/<名>/backend.json`。写一个：见 [docs/spec/manifest.md](docs/spec/manifest.md)。
需要写 Python 逻辑时，把单个 `.py` 丢进 `samplers/` `backends/` `platforms/`（仓库根、`~/.config/expf/` 或 `$EXPF_PLUGIN_DIRS`）
就多一个采样器/后端/平台，`params` 声明与清单同一套词汇：见 [docs/spec/plugins.md](docs/spec/plugins.md)。

前台跑实验与不需要跑完整实验的几个模式（详见 [docs/cli.md](docs/cli.md)）：

| 命令 | 作用 |
|---|---|
| `expf run CONFIG --serial S` | 入队并前台跟随一个完整实验：设备忙就排队，日志实时转到前台（同时一直保存在 `run_dir/runner.log`）；Ctrl-C：1 次提示 / 2 次取消本实验 / 3 次清空本设备 / 4 次放弃等待 |
| `expf validate CONFIG` | 离线校验，并打印这份配置**实际会做什么**（不连设备、不入队） |
| `expf check CONFIG --serial S` | 设备**只读**检查：回读 sysctl_nodes / boot_params 并比较，检查采样器前置条件；绝不写、不刷机 |
| `expf apply CONFIG --serial S [--boot-params]` | 写 sysctl 节点（含 zram）并回读，什么都不跑；设备上有 running 实验就拒绝 |
| `expf sample CONFIG --serial S [--duration N]` | 只启动采样器（走队列 + `idle` 后端），前台跟随，Ctrl-C 停止并落盘 |
| `expf config list/get/set/unset/test-open` | 共享偏好（编辑器命令模板等；expf UI 与 log_view 共用同一份），`--show-origin` 看每个值来自哪一层，`test-open` 测试打开 |
| `expf manifest check [路径...]` | 校验采样器/后端包的清单与 Python 插件文件（平台/后端/采样器） |

## Local GUI dashboard (expf_ui)

A local Qt dashboard for browsing config templates, selecting/editing fields
in a JSON tree, enqueueing runs into the device queue, and inspecting the
running/finished experiments (queue cursor + per-run audit).

```bash
pip install -e ".[gui]"    # one-time: registers the `expf` command (setuptools entry_points)

expf ui                            # launch the dashboard (args pass through)
expf ui --screenshot ui.png --select-template default_memstress_manifest.json
                                    # headless render to PNG (debugging)
python3 scripts/expf_ui_driver.py  # offscreen acceptance driver (QTest)
```

- 测试目标 row (above the run parameters): vector cards for **ADB / SSH / 本机** (plus one per plugin transport).
  Picking a card reshapes the device input, filters the platform list, and writes `config.transport` only when it differs
  from the platform default; 连接选项… and 测试连接 are generated from the transport's own declaration (see docs/spec/transport.md §7).
- 设备 dropdown (editable): green dot = currently probed by `adb devices -l`, grey ring = devices used before
  (`run_cursor.json` + archive). Online devices carry `product/model`; platforms declare `device_products`
  (`pixel`: oriole/raven/…, `cvd`: cvd/…), so choosing/changing the platform keeps device and
  platform consistent. Products nobody declares (e.g. Xiaomi `unknown_board`) stay **unknown** — visible, never
  auto-switched or blocked; the user decides. SSH has no device enumeration, so grey means history, not offline.
  Switching transports remembers each transport's last device; typing a new serial / `user@host` still works.
  See docs/spec/transport.md “UI 的设备下拉”.
- 首选项 (editor / template dir / output dir) is under **设置 → 首选项…** (`Ctrl+,`) and the toolbar “首选项…”. The editor
  command lives in the shared `~/.config/expf/preferences.json` (same file as the CLI and log_view).
- Cold start: the Qt platform-plugin preflight is cached by environment signature
  (`~/.cache/expf/qt_preflight.json`; `--force-preflight` re-checks), scheduler spawn runs in a background thread,
  and device-history / first queue refresh happen after the first frame. `expf ui --screenshot ...` now works
  without the `--` workaround.
- Layout: one stage + three modes — 配置 (`Ctrl+1`) / 运行 (`Ctrl+2`) / 审计 (`Ctrl+3`).
  The stage always gets the full window width; only the current mode's panel is shown,
  so no view has to share columns with an unrelated one. 模板库 is a collapsible left
  dock (`Ctrl+B`) whose state is remembered per mode (expanded in 配置, collapsed elsewhere).
  The 视图 menu switches modes, toggles 模板库, jumps to 最终 JSON (`Ctrl+J`), and resets
  the layout; mode shortcuts are editable under 设置 → 快捷键….
- 配置 panel follows the Perfetto record-page pattern: a section rail
  (backend / platform / exp_ctx / precondition / sysctl_nodes / boot_params /
  sample_config / 其它) narrows the field tree to that subtree. The template
  `name` (formerly `_template`) is shown as the panel title, not as a field.
- Templates come from `config/*.json`; checkboxes decide which fields survive
  into the submitted config (the 最终 JSON tab shows exactly what will be
  submitted). Serial / platform / exp_name are per-run toolbar parameters (设备 / 平台 / 实验名).
- "入队运行" calls `exp_lock_enqueue` (writes `run_specs/<exp_id>.json` +
  a `queued` entry in `~/.worklog/run_cursor.json`) and ensures the
  scheduler daemon is running; the scheduler is the sole process that spawns
  the standard runner (`python -m exp_framework.experiment.runner`) once a
  device is free. The cursor file stays the single source of truth for the
  queue — CLI (`expf enqueue`), agents, and the GUI all enqueue into the
  same structure, so nothing is GUI-private.
- Only backends registered in `experiment.REGISTRY` (currently `memstress`,
  `madvise_pagout`) can be launched.


## Project file layout

Design docs, queue state machine and the `expf` command reference live in
[docs/](docs/README.md); the directory layout and the boundary rule (core vs. plugins vs. tools) are in
[docs/architecture.md](docs/architecture.md) §4.

```text
.
├── README.md  SKILL.md  pyproject.toml
├── docs/                               # design & reference docs (index: docs/README.md)
├── config/                             # experiment templates (config_version: 2)
├── samplers/  backends/  platforms/  transports/   # external plugins (dir + manifest, or one .py file), same contract as built-ins
├── scripts/                            # command entry points: thin shells for tools/, migrate/clean/gen scripts
└── src/exp_framework/
    ├── cli.py  modes.py  scheduler.py  queue_control.py   # core entry points
    ├── experiment/                     # framework core: runner / config / validation / manifest / sampler & platform contracts,
    │                                   #   declared (params/outputs), pyplugins (single-file plugins), artifacts (run index)
    ├── backend/                        # built-in backends + packaged (external script) backend
    ├── platform/                       # one dir per platform; platform-specific code lives inside: pixel/, cvd/
    ├── transport/                      # how to reach the device side: adb / ssh / local (+ plugin transports)
    ├── utils/                          # cross-platform helpers (exec_proc, android_device, preferences, ...)
    ├── tools/                          # standalone analysis/build/capture scripts (core never imports them)
    └── ui/                             # expf ui (Qt dashboard)
```
