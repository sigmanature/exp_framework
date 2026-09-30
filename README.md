# Android THP 16KB Fallback Reproduction Experiment

This project runs a real-world Android app launch/background workload to compare a **16KB THP enabled** run against a **4 KB baseline with 16KB THP disabled**. It measures how often the kernel falls back from anonymous 16KB hugepages to 4KB pages.

The main output is `summary.md`, which reports:

- Number of successful 16KB anonymous hugepage allocations
- Number of fallbacks to 4KB pages
- Fallback ratio
- Memory allocation stall and compaction event counts

## What you need

- An Android device connected via adb
- A rooted device (the script wraps root commands with `su -c` by default; if you already ran `adb root`, use `--no-use-su` instead)
- Python 3.10 or newer
- A kernel that exposes both of these paths:
  - `/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled`
- `/sys/kernel/mm/transparent_hugepage/hugepages-16kB/stats`
- Some apps installed on the device that you want to test

## Python environment

Install the Python environment with:

```bash
python3 -m pip install -r requirements.txt
```

## Reproduction Commands

Replace `<YOUR_DEVICE_SERIAL>` with your device's adb serial from `adb devices`.

### 1) 4 KB baseline (16KB THP disabled)

The main script never touches the THP mode; it is your job to set it before the run. For the baseline run, set `hugepages-16kB/enabled` to `none` first.

```bash
adb -s <YOUR_DEVICE_SERIAL> shell "su -c 'echo none > /sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled'"
python3 scripts/run_memstress_and_collect_logs.py \
  --serial <YOUR_DEVICE_SERIAL> \
  --from-manifest config/default_memstress_manifest.json \
  --out ./output                # base：实际运行目录 = <base>/<exp_id>，自动按时间排布

adb -s <YOUR_DEVICE_SERIAL> shell "su -c 'cat /sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled'"
```

The final `cat` should still show `[none]` for `hugepages-16kB/enabled`.

### 2) 16 KB THP run (16KB THP enabled)

```bash
adb -s <YOUR_DEVICE_SERIAL> shell "su -c 'echo always > /sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled'"
adb -s <YOUR_DEVICE_SERIAL> shell "su -c 'echo always > /sys/kernel/mm/transparent_hugepage/defrag'"
python3 scripts/run_memstress_and_collect_logs.py \
  --serial <YOUR_DEVICE_SERIAL> \
  --from-manifest config/default_memstress_manifest.json \
  --out ./output

adb -s <YOUR_DEVICE_SERIAL> shell "su -c 'cat /sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled'"
```
**It's not suggested to change the random seed in default_memstress_manifest.json.**
## How to adapt it to your own device

### Replace the package list

If you want run the experiment with your own apps,a quick way to get installed package names:

```bash
adb shell pm list packages | sed 's/package://' > my_packages.txt
```

Then edit the `packages` field in `config/default_memstress_manifest.json`, or create a new manifest file.


### If you are using adb root

If you already ran `adb root`, add `--no-use-su` to skip the `su -c` wrapper:

```bash
python3 scripts/run_memstress_and_collect_logs.py \
  --serial <YOUR_DEVICE_SERIAL> \
  --from-manifest config/default_memstress_manifest.json \
  --out ./output \
  --no-use-su
```

### Change a single parameter

For example, to use a different output directory:

```bash
python3 scripts/run_memstress_and_collect_logs.py \
  --serial <YOUR_DEVICE_SERIAL> \
  --from-manifest config/default_memstress_manifest.json \
  --out ./output
```

### Manifest parameters explained

`config/default_memstress_manifest.json` is the default configuration file. You normally do not need to change it, but if you want to tune the experiment, these are the fields you can edit:

| Field | Meaning |
|---|---|
| `serial` | The adb serial of the target device. The command-line `--serial` overrides this value. |
| `config.counters` | The kernel THP stats counters to sample. The default set is `anon_fault_alloc`, `anon_fault_fallback`, `anon_fault_fallback_charge`, `split`, `swpin`, `swpout`, `zswpout`. |
| `config.interval_s` | How often, in seconds, the script reads the THP stats. Default is 60 seconds. |
| `config.use_su` | Whether to wrap root commands with `su -c`. Default is `true`. Set to `false` if you already ran `adb root`. |
| `config.no_network_check` | Whether to skip the network connectivity check. Default is `true`, so the network check is skipped. |
| `config.max_cycles` | Total number of memstress cycles. In each cycle the script launches a burst of apps. Default is 120. |
| `config.memstress.packages` | The list of package names that the workload will launch. This is the most common field to change for your own device. |
| `config.memstress.burst_size` | How many apps to launch in each cycle. Default is 4. |
| `config.memstress.hold_ms` | How long, in milliseconds, each app stays in the foreground before going home. Default is 15. |
| `config.memstress.launch_gap_ms` | Delay in milliseconds between app launches within the same cycle. Default is 15. |
| `config.memstress.cycle_sleep_ms` | Delay in milliseconds between the end of one cycle and the start of the next. Default is 1000. |
| `config.memstress.seed` | Random seed for shuffling the app order. Fixing this makes the experiment reproducible. Default is 20260617. |
| `config.memstress.mode` | `launch_only` (default) launches and holds apps. `interactive` adds a touch step; you usually do not need it. |
| `config.buddyinfo_interval_s` | How often to sample `/proc/buddyinfo`. Set to 0 to disable. Default is 0. |
| `config.vmstat_interval_s` | How often to sample `/proc/vmstat`. Set to 0 to disable. Default is 10. |

Full list of command-line parameters:

```bash
python3 scripts/run_memstress_and_collect_logs.py --help
```

## What output you will get

`--out <base>` 只指定基础目录，实际运行目录自动为 `<base>/<exp_id>`（exp_id = `[exp_name_]时间戳`，秒级唯一，可用 `--exp-name` 加可读前缀）。每次运行生成独立子目录，历史不覆盖。

Each run dir will contain:

- `raw_samples.csv`: raw cumulative kernel counter values
- `derived.csv`: per-window deltas and the fallback ratio
- `summary.md`: the final summary report
- `run_manifest.json`: the complete parameters and runtime record of this run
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

两个现成模板（cvd 的路径、端口、镜像目录已按本机填好；换机器需改 `config.platform.config`）：

- `config/cvd_16k_baseline.json`：`kfragd_enabled=0`
- `config/cvd_16k_aggressive.json`：`kfragd_enabled=1`

两者唯一差异就是这个 sysctl knob 和 `exp_name`。请分别独立跑（先 baseline、再 aggressive），不要交替。

先让 `exp_framework` 包可被 python 导入（任选一种，首次执行一次）：

```bash
python3 -m pip install -e .        # 方式一：安装本仓库（src 布局）
# 或方式二：给下面的命令加 PYTHONPATH=src 前缀
```

```bash
python3 -m exp_framework.experiment.runner \
  --serial 127.0.0.1:16532 \
  --from-config config/cvd_16k_baseline.json \
  --out ./output
# aggressive：把 --from-config 换成 config/cvd_16k_aggressive.json
```

前置条件与注意：

- CVD 实例（B profile，端口 16532）可以被 launch；已经在跑则直接复用。
- 同一个串口同时只允许一个实验：框架用设备锁（`exp_lock`）串行化，重复启动会被拒绝，不会并行互踩。
- 默认跑完保活 CVD（`config.platform.config.stop_on_exit=false`）；要跑完自动停机就把它改成 `true`。
- 产物与 pixel 一致（`summary.md` / `derived.csv` / `run_manifest.json`），另多出 `cvd.log`、`pre_snapshot.txt`、`state/restart_ledger.tsv`，记录设备拉起与 zram/装包证据。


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

- Layout: five dockable panels — 模板库 / 配置 / 最终 JSON / 运行队列 / 运行审计.
  Each can be dragged, floated into its own window, closed and restored from
  the 视图 menu (视图 → 重置布局 restores the default); the layout persists.
- 配置 panel follows the Perfetto record-page pattern: a section rail
  (backend / platform / exp_ctx / precondition / sysctl_nodes / boot_params /
  sample_config / 其它) narrows the field tree to that subtree. The template
  `name` (formerly `_template`) is shown as the panel title, not as a field.
- Templates come from `config/*.json`; checkboxes decide which fields survive
  into the submitted config (the bottom JSON preview shows exactly what will
  be submitted). Serial / platform / exp_name are per-run toolbar parameters (设备 / 平台 / 实验名).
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
[docs/](docs/README.md).

```text
.
├── README.md                           # this file
├── pyproject.toml                      # standard Python project (src layout)
├── docs/                               # design & reference docs (index: docs/README.md)
├── config/
│   ├── default_memstress_manifest.json # default experiment configuration
│   └── cvd_16k_{baseline,aggressive}.json # Cuttlefish 16K A/B templates
├── scripts/                            # thin-shell entry points (path-compatible)
│   ├── run_memstress_and_collect_logs.py   # main script entry
│   ├── expf_ui.py                          # local GUI dashboard entry
│   └── expf_ui_driver.py                   # GUI acceptance driver (offscreen)
└── src/exp_framework/                  # core library
    ├── run_memstress_and_collect_logs.py   # main script implementation
    ├── derive_metrics.py                   # generates derived.csv and summary.md
    ├── backend/                            # case axis: memstress, madvise_pagout, frag_ab
    ├── platform/                           # platform axis: pixel, cvd
    ├── experiment/                         # framework: runner / sample / config
    ├── ui/                                 # expf_ui: Qt dashboard (model/queue/audit)
    └── utils/                              # modules required by the main script
```