---
name: expf-run
description: >
  在设备上跑内核/系统实验、看队列和运行状态、取消、查某次运行的结果时，优先用 `expf` 命令：
  一份 JSON 配置声明要设的内核开关、负载和采样，`expf run` / `expf enqueue` 负责设置并读回开关、排队、运行、收集产物。
  设备可以是安卓（adb）、Linux 服务器（ssh）或本机。同一台设备上的实验严格先进先出，用队列可以避免上一个实验没结束就启动下一个。
  触发场景：跑实验、入队、排一批、看现在有什么在跑、看日志、停掉实验、检查某台设备当前开关状态、只采样不改设备。
---

# 用 expf 跑实验

配置怎么写、怎么改，见 `expf-config`。这个 skill 只管"配置有了，怎么让它跑起来、看着它、拿结果"。

## 最常用的两条

```bash
expf run     <配置.json>                     # 入队并前台跟随到结束；设备忙就排队，日志实时输出
expf enqueue <配置.json> --serial <设备>      # 只入队，不等；适合排一批
```

设备标识（`--serial`）缺省取配置里的 `exp_ctx.serial`。安卓是 `adb devices` 里的序列号，ssh 是 `user@host`，本机是 `local`。

## 入队后必须挂后台等待（agent 硬规则）

在 opencode 里，`expf enqueue`（包括 `expf matrix --enqueue`）之后，**必须立刻**起一个后台 shell：

```bash
expf wait <exp_id>... --poll-s 60; echo "WAIT_RC=$?"
```

后台命令退出时 opencode 会自动唤醒模型，实验结束（或失败）就能接着往下做；不挂这个等待，就等于把"实验跑完了没有"交给用户手动来问。

规则：

- 用 `expf wait`，**不要用 `wait-free`**。`wait-free` 等的是"设备空闲"，两条 queued 之间的调度空档会提前返回，也不带结果。
- exp_id 从入队输出里取（`queued:N exp_id=...`）；批量入队就把所有 id 放进同一条 `wait`。
- `expf run` 是前台跟随，不需要再挂 `wait`。
- 退出码：`0` 全部成功 / `1` 超时 / `2` 找不到 exp_id / `3` 有实验没成功。
  **返回 3 时先读 `run_manifest.json` 和 `runner.log`，再决定下一步。**
- 等待期间不要轮询 `expf list` 或 tail 日志；等通知。真要中途看，看一次就够。
- 需要更细粒度（每个框架轮、或只在失败时醒来）的 `expf watch --until ...` 还在设计里；现在先用 `wait` 覆盖整场。

实验结束后先看这两份：

```text
<run_dir>/run_manifest.json   status / stop_reason / rounds[] / backend_rounds[]
<run_dir>/runner.log          框架与后端的实时日志
```

## 看状态、停掉

```bash
expf status [--serial X]     # 设备状态（不给 serial = 全局视图）
expf list | peek | log       # 队列全表 / 队首 queued 项 / 某次运行的 runner.log
expf wait-free --serial X    # 等设备空闲
expf cancel <exp_id>...      # queued 撤销；running 发 SIGTERM
expf start-now <exp_id>      # 延时项立即开始（不插队）
expf clear                   # 危险：撤销所有 queued 并停止所有 running，涉及别人的实验，先确认
```

`expf ensure-sched` 保证常驻调度器在跑（`run` / `enqueue` 会自己调用，一般不用手动）。

## 不跑完整实验的几种用法

```bash
expf validate <配置>                 # 离线：这份配置会做什么、需不需要 root，不碰设备
expf check    <配置> --serial X      # 连设备只读：读回 sysctl_nodes / boot_params 当前值并和配置比较
expf apply    <配置> --serial X      # 只设开关并读回，什么都不跑，不入队（设备上有实验在跑时拒绝）
expf sample   <配置> --serial X      # 只采样（去掉所有改设备的部分），Ctrl-C 停止并落盘
```

这些适合手动排查或只想看一眼；大多数时候直接写好配置然后 `run` / `enqueue` 就够了。直接用 `adb` / `ssh` 也没问题，
只是改过的开关不会被记录，也不会被读回核对。

## 要点

- 框架只"设置并读回"，**不会在实验结束后还原**；重启设备即复位。
- `sysctl_nodes` 读回的值与配置不一致会直接中止，这是设计，不是故障。
- 没有 root 的机器：`local` / `ssh` 目标上只读采样不需要 root，`expf validate` 会写明"需要 root: 是/否"以及原因。
- 一次运行的目录里有什么：`run_manifest.json`（完整配置与结果摘要）、`artifacts.json`（每个文件是什么）、各采样器的数据。
  详见仓库 `docs/spec/artifacts.md`。

## 不确定时

- 某个命令的全部选项：`expf <命令> --help`，或仓库 `docs/cli.md`。
- 可运行的小例子（从不接设备的本机 hello 开始）：仓库 `examples/`。
