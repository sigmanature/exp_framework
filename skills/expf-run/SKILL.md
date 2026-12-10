---
name: expf-run
description: >
  在设备上跑内核/系统实验、看队列和运行状态、取消、查某次运行的结果时，优先用 `expf` 命令：
  一份 JSON 配置声明要设的内核开关、负载和采样，`expf run` / `expf enqueue` 负责设置并读回开关、排队、运行、收集产物。
  设备可以是安卓（adb）、Linux 服务器（ssh）或本机。同一台设备上的实验严格先进先出，用队列可以避免上一个实验没结束就启动下一个。
  触发场景：跑实验、入队、排一批、看现在有什么在跑、看日志、停掉实验、检查某台设备当前开关状态、只采样不改设备。
---

# 用 expf 跑实验

配置怎么写、怎么改，见 `expf-config`。这里只管“配置有了，怎么让它跑、看着它、拿结果”。

## 最常用的两条
```bash
expf run     <配置>                       # 入队并前台跟随到结束；设备忙就排队，日志实时输出
expf enqueue --config <配置> --serial <设备>   # 只入队，不等；适合排一批
```

配置写 `NAME`（不带路径）时，在配置集群里找；`expf configs path` 打印目录。设备标识缺省取 `exp_ctx.serial`。

## 入队后必须挂后台等待（agent 硬规则）

`expf enqueue` 之后（批量入队同理），**必须立刻**起一个后台 shell：

```bash
expf wait <exp_id>... --poll-s 60; echo "WAIT_RC=$?"
```

后台命令退出时 opencode 会自动唤醒模型，实验结束（或失败）就能接着做。规则：

- 用 `expf wait`，**不要用 `expf wait-free`**：后者只看“设备空闲”，queued 之间的调度空档会提前返回，也不带结果。
- exp_id 从入队输出里取（`queued:N exp_id=...`）；批量入队把 id 放进同一条 `wait`。
- `expf run` 是前台跟随，不需要再挂 `wait`。
- 退出码：`0` 全部成功 / `1` 超时 / `2` 找不到 exp_id / `3` 有实验没成功。
  返回 3 时先读 `run_manifest.json` 和 `runner.log`，再决定下一步。
- 等待期间不要轮询 `expf list` 或 tail 日志；等通知。真要中途看，看一次就够。

结束后先看 `<run_dir>/run_manifest.json`（status / stop_reason / rounds）和 `runner.log`。

## 看状态、调整队列

```bash
expf devices                 # adb devices -l + 按 product 推断平台（只读）
expf status [--serial X]     # 设备状态（不给 serial = 全局视图）
expf list | peek | log       # 队列全表 / 队首 queued 项 / 某次运行的 runner.log
expf move <exp_id> [--tail|--before ID|--after ID|--index N]   # 调整 queued 位置
expf cancel <exp_id>...      # queued 撤销；running 发 SIGTERM
expf start-now <exp_id>      # 延时项立即开始（不插队）
expf clear                   # 危险：撤销所有 queued 并停止所有 running，先确认
```

`expf ensure-sched` 保证常驻调度器在跑（`run` / `enqueue` 会自己调用，一般不用手动）。

## 不跑完整实验的几种用法

```bash
expf validate <配置>                 # 离线：这份配置会做什么、需不需要 root，不碰设备
expf check    <配置> --serial X      # 连设备只读：读回 sysctl_nodes / boot_params 当前值并比较
expf apply    <配置> --serial X      # 只设开关并读回，什么都不跑，不入队（设备有实验在跑时拒绝）
expf sample   <配置> --serial X      # 只采样（去掉所有改设备的部分），Ctrl-C 停止并落盘
```

## 要点

- 框架只“设置并读回”，**不会在实验结束后还原**；重启设备即复位。
- `sysctl_nodes` 读回值与配置不一致会直接中止，这是设计，不是故障。
- 没有 root 的机器：`local` / `ssh` 目标上只读采样不需要 root，`expf validate` 会写明原因。
- 运行目录里有什么：`run_manifest.json`（完整配置与结果摘要）、`artifacts.json`（每个文件是什么）、采样器数据；详见 `docs/spec/artifacts.md`。
- 某个命令的全部选项：`expf <命令> --help`，或仓库 `docs/cli.md`；小例子在 `examples/`。
