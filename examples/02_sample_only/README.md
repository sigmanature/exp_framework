# 02 · 只采样：同一份实验配置，用 `expf sample` 只看不改

**做什么**：这份配置里写了 `sysctl_nodes`（要把 `swappiness` 设成 10）。`expf sample` 把它变成"只采样"——**后端换成 `idle`，把所有会改设备状态的东西剥掉**
（`sysctl_nodes`、`zram`、`vendor_hooks`、`boot_params`、`precondition`、`rounds`、平台设置），`sample_config` 原样保留。
**为什么需要**：你想先看看设备现在的状态长什么样、或者在别人的实验进行时旁观，而不是真的去改它。

```bash
expf sample examples/02_sample_only/sample_only.json --duration 10
```

不给 `--duration` 就一直采到 Ctrl-C；Ctrl-C 等价于取消，采样器会先把已采的落盘再退出。

## 你会看到

它先打印**剥掉了什么**，再入队并在前台跟随：

```
sample  采样器 vmstat  设备 local  持续 6.0s
  已剥离: sysctl_nodes / boot_params / precondition / platform 设置 / rounds / zram / vendor_hooks；后端 = idle
queued:1 exp_id=sample_local_... platform=linux device=local run_dir=...
[sample_local_...] 状态: running
[sample_local_...] 状态: done
[local] done. samples=4 errors=0
```

产物目录里**没有**对 `swappiness` 的任何写入——那一项根本没被执行。

**平台自己的"改设备动作"也会被关掉**：`linux` 平台默认每轮把 CPU 调频固定成 `performance` 并关 turbo，`expf sample` 会显式把这两项置空；
`pixel` 的冷却和锁频同理。所以只采样在没有 root 的机器上也能跑，在有 root 的机器上也不会悄悄改 CPU 状态。
（写自己的平台时，如果它有"默认会改设备"的准备动作，覆盖 `sample_only_settings()` 告诉框架怎么关。）

## 和 `expf run` 的区别

| | `expf run` | `expf sample` |
|---|---|---|
| 改设备状态 | 按配置改（sysctl / zram / vendor_hooks …） | **不改**（全部剥掉） |
| 后端 | 配置里写的 | 固定 `idle` |
| Ctrl-C | 分级：提示 → 取消本实验 → 清空本设备 → 放弃等待 | 两级：取消 → 放弃等待 |
