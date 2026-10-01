# 调度器（scheduler）

`src/exp_framework/scheduler.py`。唯一负责拉起 runner 的常驻进程；
不依赖 GUI，关掉 GUI 不影响队列推进。

## 1. 每拍动作（默认 5s）

对每个队列键：

1. 有 `running`：检查自愈（见 §3），不拉新的。
2. 无 `running` 且队首是 `queued`：若队首仍在延时期（`not_before` 在未来）则本拍
   跳过该队列（不越过它）；否则 spawn runner
   （`python -m exp_framework.experiment.runner --serial <s> --claim-key <platform:device>`，
   `start_new_session=True`，stdout/stderr 追加到 `<run_dir>/runner.log`），
   然后把子进程 pid 盖到队首 `launch_pid`（`exp_lock_stamp_head`）。
3. runner 启动后按印记认领队首（`queued → running`），从项里读
   `exp_id/config_path/run_dir`；调度器不通过命令行传这些。

## 2. 单实例与进程卫生

- `~/.worklog/expf/scheduler.pid` + `flock`：第二个实例直接退出。
  `EXP_SCHED_PIDFILE` 可重定向（单测用）。日志：`~/.worklog/expf/scheduler.log`。
- 每拍 `waitpid(-1, WNOHANG)` 回收所有已退出的 runner 子进程（不依赖 Popen
  对象，re-exec 后仍有效）。`_pid_alive` 把僵尸（`/proc/<pid>/stat` 状态 `Z`）
  视为已死，否则自愈判断会被僵尸骗过。

## 3. 自愈

| 场景 | 动作 |
|---|---|
| `running` 项 pid 已死且心跳陈旧（> `STALE_HEARTBEAT_S`=120s） | → `failed`（`device_lost`），下一拍继续队首 |
| 已盖印但 runner 迟迟未认领（launch pid 死且 > `MAX_LAUNCH_AGE_S`=120s） | 清占位重试；连续 `RETRY_MAX`=3 次 → `failed`（`sched_failed`） |
| spawn 抛异常 | 计数重试；达上限 → `failed`（`sched_failed`） |
| 调度器自身死亡 | 任意入口 `expf ensure-sched` / `expf enqueue` 幂等拉起 |

## 4. 代码更新

代码版本 = `src/exp_framework/**/*.py` 的**内容**哈希（`utils/code_version.py`；
只改 mtime 不算变更）。

- **调度器自己**：每拍比对「加载时的版本」与「磁盘版本」，不同 → 先在子进程里
  试导入新代码（scheduler + runner）；成功则 `os.execv` 原地重启（pid 不变、
  子进程关系保留），失败（改到一半/语法错）则继续用旧代码，下拍再试。
  调度器无状态（队列全在 cursor），重启不影响在跑的 runner。
- **runner**：每个 run 是新进程，拉起时从磁盘加载代码；**已在跑的 run 不会
  用上之后的修改**（Python 无安全的热重载）。要用新代码重跑见 `expf restart`
  （[../cli.md](../cli.md)）。
