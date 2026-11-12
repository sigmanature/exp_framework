# madvise_pagout

`MADV_PAGEOUT` 微基准：同一段匿名内存，测 `madvise(MADV_PAGEOUT)` 把它压进 zram 的耗时，
以及（可选）读回来（swapin）的耗时和压缩行为。受控变量是 **folio 粒度 × zram 大块压缩 × 数据 pattern**。

这是 expf 的打包后端（`runs_on: host`）：`prepare.sh` / `run.sh` 跑在**主机**上，自己用 `adb`
连设备。只支持 **android + adb**（`backend.json` 里 `requires_os: ["android"]`，linux 目标在
`expf validate` 阶段就会被拒绝）。

## 三种 mode

| mode | `hugepages-16kB/enabled` | `zram_multi_pages_bypass` | 含义 |
|---|---|---|---|
| `4k` | never | 1 | 纯 4K folio |
| `16k_bypass` | always | 1 | 16K folio，写回时拆成 4K 压缩 |
| `16k_no_bypass` | always | 0 | 16K folio 整块压缩（需要内核多页压缩补丁） |

`zram_multi_pages_bypass` 由框架的 `config.zram.multi_pages_bypass` 负责写；本后端只**回读校验**。
内核没有这个节点时，`4k` / `16k_bypass` 照常（等价 bypass=1），`16k_no_bypass` 直接失败。

## 时序（为什么分两个脚本）

```
prepare 钩子（采样启动前）
  编译/复用 bench -> push 二进制、设备脚本、device.env
  -> device_prepare.sh：能力检测 -> zram 生命周期 -> 16K mTHP -> 锁频
                        -> 可选 stop framework -> 静置 -> 基线快照

entry（采样窗口内）
  device_run_bench.sh：校验 mode（回读 thp/bypass）-> 前后快照
                       -> taskset 启动 bench（单进程跑完 N 轮）-> 轮数校验
  -> 拉回产物 -> parse_bench.awk 转 TSV -> zs_gap -> summary.md
```

framework_stop、zram reset、锁频如果放在 entry 里，会让 vmstat/tasktime/logcat 采到“准备过程”，
perf100 那类配置的 simpleperf 也会先 attach 到错误状态，所以必须留在 prepare。

## 用 expf 跑

```sh
expf explain backend madvise_pagout          # 全部参数与默认值
expf validate config/madvise_4k_base_10r.json
expf enqueue --config config/madvise_4k_base_10r.json --serial <serial>
```

最小 backend 配置：

```json
{"backend": {"name": "madvise_pagout", "config": {"mode": "4k", "bench_rounds": 10}}}
```

**顶层 `config.rounds` 必须为 1。** 打包后端拿不到框架轮数，无法像原来的 Python 后端那样在
prepare 里拒绝；内部轮数用 `bench_rounds`（一个 bench 进程跑完，进程启停不混进轮间噪声）。

## 不经过 expf 单独跑

```sh
backends/madvise_pagout/prepare.sh --modes 4k --rounds 10 --serial <serial>
backends/madvise_pagout/run.sh     --modes 4k --rounds 10 --serial <serial>
```

`--dry-run` 只打印将执行的命令和 `device.env`，不连设备。结果默认写到
`backends/madvise_pagout/results/run_<时间戳>/`（可用 `OUT_BASE=` 覆盖）。

编译：有 NDK 时每次运行都重编（源码改了不会悄悄跑旧二进制）；没有 NDK 时复用随包提交的
`out/madvise_pagout_bench`（aarch64），但要求 `src/bench.c` 的 sha256 与 `out/bench.c.sha256`
一致，否则直接失败。NDK 路径默认 `$NDK` 或 `/home/user/android-sdk/ndk/android-ndk-r27d`。

## 产物

```
<EXPF_OUT 或 results/run_*>/ 
├── prepare.log                 # 设备准备每一步的回读值
├── device.env                  # 本次下发给设备的全部参数
├── backend_result.json         # mode/pattern/alg/bypass/thp16k 等结构化结果
├── all.tsv                     # 每轮一行（列定义见 tools/parse_bench.awk）
├── summary.md                  # 按 group 的均值/中位数/min/max + 健康检查
└── <group>/
    ├── bench.log               # bench 原始 stdout（审计用，别删）
    ├── env.txt                 # 实测 alg / thp16k / bypass / swap / kernel
    ├── <group>.tsv             # 每轮一行
    ├── fault_probe.log         # fault_probe=1 时才有
    ├── mm_stat.before.txt / after.txt
    ├── mp_stat.before.txt / after.txt
    ├── zs_classes.before.txt / after.txt
    └── zs_gap.before.txt / after.txt
```

`bench_rounds` 轮会在 stdout 里逐轮打印 `round i/N ok fill_s=... pageout_s=...`，
框架据此写 `run_manifest.json` 的 `backend_rounds[]`。

## 健康检查（不静默）

- `mode` 的 thp16k / bypass 在每个阶段都回读校验，不信上一步；
- `swapin=1` 时所有轮次 `swap_before_kb=0` → 判失败（pageout 根本没换出）；
- swapin 后仍有 swap entry 残留 → WARN；
- `same_delta > 0` → bench 和 summary 都会 WARN：这些页走了 zram same-filled 快路径，压缩比不能当算法性能看；
- 轮数少于 `bench_rounds` → 判失败。
