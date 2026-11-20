# 采样模式（`sample_config.mode`）

一份配置可以带三档采样：调试阶段全开，长测 / 非调试阶段只留轻量采样，或者完全不采。
切换用一条命令；采样器的键和参数一直留在配置里，切回去就恢复。

## 1. 用户怎么用

```bash
expf sampling ~/runs/cfg.json              # 看当前模式和它实际会采什么
expf sampling ~/runs/cfg.json light        # 轻采样
expf sampling ~/runs/cfg.json off          # 不采样
expf sampling ~/runs/cfg.json on           # 全量（on = full）
expf sampling ~/runs/cfg.json --dry-run    # 只预览，不写文件
```

命令只改 `sample_config.mode` 一个键。改完先按 `expf validate` 同一套规则校验，通过才原子写出；
不通过就拒绝，原文件不动。已经在跑 / 已经入队的实验不受影响——它们读的是入队时写下的配置快照
（`run_specs/<exp_id>.json`），下一次 `expf enqueue` 才用新值。

## 2. 三档语义

| `mode` | 本轮启动哪些采样器 | 典型场景 |
|---|---|---|
| `full`（缺省） | 配置里列出的全部采样器（`enabled: false` 的除外） | 调试、复现、只跑一两次的实验 |
| `light` | 只保留声明了 `light` 的采样器；`vmstat` 固定保留 | 长测、回归、非调试阶段 |
| `off` | 一个都不启动，工作负载照跑 | 只关心负载结果 / 设备日志，不想让采样占资源 |

不写 `mode` 等于 `full`，所以老配置行为完全不变。

`off` 时 `run_manifest.json` 记 `sampling: disabled`；`light` / `full` 记在
`sample_config.mode` 里，事后能看出这一轮是哪一档。

### 与旧开关 `enabled` 的关系

`sample_config.enabled: false` 是更早的总开关，仍然有效，且**优先级高于 `mode`**：
两者同时存在时按 `off` 处理。`expf sampling` 切模式时会把旧的 `enabled` 删掉，避免两个开关打架。

## 3. 谁算轻采样

由采样器自己声明，不在框架里写死：

- 清单包（`samplers/<名>/sampler.json`）：`"light": true`
- Python 采样器：类属性 `light = True`

当前声明为轻采样的是：

| 采样器 | 为什么保留 |
|---|---|
| `vmstat` | 基线证据；**固定保留**，配置没列出也会补上 |
| `counters` | 只读十几个 mTHP 统计文件 |
| `buddyinfo` | 只读 `/proc/buddyinfo` |
| `thermal` | 只读若干 thermal zone |
| `cpufreq` | 只读各 CPU 的 `scaling_cur_freq` |
| `tasktime` | 一次进程 CPU 时间分桶，成本低，是调度侧基线 |

`trace`、`smaps`、`simpleperf`、`perfetto`、`procmem`、`mlat`、`pgl`、`scudo` 等重采样不在其中。
要给某个采样器加进来，只改它自己的声明，不用改框架。

### `vmstat` 的例外

`light` 的定义是“vmstat + 声明 light 的采样器”，所以配置里没写 `vmstat` 时也会自动补上，
并在合并结果里记 `light_added: ["vmstat"]`（进 `run_manifest.json`）。
如果配置里明确写了 `vmstat: { "enabled": false }`，则尊重这个选择，不强制打开。

## 4. 关闭的采样器参数不会丢

`light` / `off` 只是把对应采样器的 `enabled` 置为 `false`，键和参数原样保留在合并结果里。
切回 `full` 不需要重新补配置，`run_manifest.json` 里也能看到“这轮为什么没采”。

## 5. UI

`expf ui` 的配置页顶部有“采样模式”下拉（`full` / `light` / `off`），语义与命令完全相同：

- 只写 `sample_config.mode` 一个键，采样器的勾选与参数不动；
- 配置里写的是旧的 `sample_config.enabled: false` 时，下拉显示 `off`；切到 `light` / `full` 会把 `enabled` 同步为 `true`；
- 采样总开关取消勾选 = 不采样；重新勾选会恢复之前的模式，**不会**把你单独取消勾选的采样器重新打开。

## 6. 和 logcat / 崩溃检测的关系

`logcat` 不是 `sample_config` 里的可选采样器：后端解析出目标包就启动，用于崩溃检测。

- `light`：**保留** logcat / 崩溃检测（它不影响采样数据，但能在负载崩溃时及时停下）。
- `off`：runner 整轮跳过采样启动，logcat 也不启动；这是 `off` 的既定语义。
