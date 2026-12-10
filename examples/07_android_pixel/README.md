# 07 · 安卓设备（adb）：app 冷启动压力 + 采样

> 这份配置通过了 `expf validate`，但还没有在一台真实设备上完整跑过；下面的命令和说明依据框架的设计与文档，不是某次运行的输出。

**做什么**：通过 `adb` 控制一台 Pixel，对 `com.android.settings` 做 5 轮冷启动压力，同时周期采样 `vmstat` 和 `buddyinfo`。
**为什么**：这是框架最早支持的场景。传输是 `adb`（`pixel` 平台的默认），设备标识是 `adb devices` 里的序列号，或无线 adb 的 `ip:端口`。

```bash
adb devices                                         # 找到序列号，替换配置里的 YOUR_SERIAL
expf validate examples/07_android_pixel/pixel.json
expf run examples/07_android_pixel/pixel.json --serial <序列号>
```

## 要点

- **需要 root**：安卓上读很多节点本来就要 root，所以 `adb` 传输的特权探测**保持严格**（不像 `local` / `ssh` 那样可以降级）——
  先试 `adb root`，不行再试 `su -c`，都不行就在改任何东西之前停下。
- `platform.cooldown` / `lock_freq`：冷却到安全温度再开跑 / 把 CPU 锁到最大频率的约 75%。本例都关着（`false`）。
- 队列按 `平台:设备` 分片，同一台设备上的实验严格 FIFO、设备忙就排在后面（`expf run` 会告诉你前面还有几个）。
- 想重启设备让每轮都从干净状态开始：`precondition: {"mode": "per_round", "restart": true}`。

安卓专用的采样器（`logcat`、`simpleperf`、`power`、`tasktime`）和后端（`memstress`、`douyin_swipe`、`frag_ab`、`madvise_pagout`）
在 Linux 目标上会被**校验阶段**拒绝，并说清楚原因（`expf explain <名字>` 里写着"目标系统"）。
