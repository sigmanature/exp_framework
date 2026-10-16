# Memstress 策略（`backend/memstress.py`）

memstress 后端的工作负载：每个 cycle 从 `packages` 里取 `burst_size` 个包，依次冷/热启动，驻留 `hold_ms` 后回到桌面。
配置在 `config.backend.config`（见 README 的参数表），用 `expf enqueue` 跑；本文只讲**策略与产物**，不重复参数表。

## 启动与驻留

- 设备端脚本里用 `timeout 10 am start -W -n <component>` 启动（**带 `-W`**，等目标 Activity resumed）。
  `-W` 超过 10 秒（返回码 124）算一次启动挂死：脚本会抓一份现场快照到设备端 `hang_snapshot.log`
  （`dumpsys activity`、`dmesg`、dropbox ANR 列表），按一下 HOME 并关系统弹窗，然后**立即进入下一个包**。
- 每次成功启动后，睡 `hold_ms`，再按 HOME（`home_after_launch`，默认开）退到桌面。
  `home_after_launch=false` 配合较大的 `hold_ms`，等价于“启动后停留 N 秒”，用来测稳态而不是瞬时冲刷。
- `home_before_launch=true` 时，每次启动**之前**先 HOME 并关系统弹窗，避免上一个应用的欢迎页或授权弹窗占着前台，
  让这次 `am start -W` 等不到目标 Activity（实测微信的 `WelcomeActivity` 会挡住后面的应用）。HOME 在启动之前，
  所以启动之后的 `hold_ms` 语义不变。
- 不使用 `am force-stop`，也不做任何 LRU 淘汰：目的是“快速切进去再回桌面，但不杀”的负载。
- `seed` 给定：用常驻的 `random.Random(seed)` 每个 cycle 洗牌后取前 `burst_size` 个；`seed` 缺省或为 null：
  顺序取连续的 `burst_size` 个，到末尾环绕。

## launch gate：启动失败会让实验失败

每个 cycle 结束后检查：有错误，或者一个都没启动成功，就记入 `launch_failures` 并让这次实验失败
（日志里会打印 `launch gate failed at cycle N`）。所以“某个包起不来”不会被静默吞掉。

## 崩溃签名检测

后端有目标包时，框架的 `logcat` 采样器会流式读取 logcat，并检测目标包的崩溃签名：
`am_crash` 与 `ClassNotFoundException` / `NoClassDefFoundError` / `ClassNotFoundError` 紧邻出现（oat/dex 损坏的典型症状）。
检测到就写 `crash_signature.json` 并**提前停止实验**。这是实验正确性的一部分，所以不由 `sample_config` 开关控制；
是否启用记在 `run_manifest.json` 的 `crash_detection`。

## 极端搅动的参数组合

```jsonc
"burst_size": 1, "hold_ms": 200, "launch_gap_ms": 0, "cycle_sleep_ms": 0
```

## 验证行为

- 每个 cycle 一行：`<run_dir>/memstress/cycle_log.jsonl`，字段 `{cycle, launched, errors, ts}`
  - `launched`：本 cycle 成功启动的组件
  - `errors`：本 cycle 的启动错误
- 汇总在 `run_manifest.json`：`launch_failures`、`timing`（启动耗时 p50/p90/max、总耗时、超时扣除）。
