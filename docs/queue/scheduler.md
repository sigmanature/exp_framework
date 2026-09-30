# 调度器（scheduler）

`src/exp_framework/scheduler.py`。唯一负责拉起 runner 的常驻进程；
不依赖 GUI，关掉 GUI 不影响队列推进。

## 1. 每拍动作（默认 5s）

对每个队列键：

1. 有 `running`：检查自愈（见 §3），不拉新的。
2. 无 `running` 且队首是 `queued`：spawn runner
   （`python -m exp_framework.experiment.runner --serial <s> --claim-key <platform:device>`，
   `start_new_session=True`，stdout/stderr 追加到 `<run_dir>/runner.log`），
   然后把子进程 pid 盖到队首 `launch_pid`（`exp_lock_stamp_head`）。
3. runner 启动后按印记认领队首（`queued → running`），从项里读
   `exp_id/config_path/run_dir`；调度器不通过命令行传这些。

## 2. 单实例

`~/.worklog/expf/scheduler.pid` + `flock`：第二个实例直接退出。
`EXP_SCHED_PIDFILE` 可重定向（单测用）。

## 3. 自愈

| 场景 | 动作 |
|---|---|
| `running` 项 pid 已死且心跳陈旧（> `STALE_HEARTBEAT_S`=120s） | → `failed`（`device_lost`），下一拍继续队首 |
| 已盖印但 runner 迟迟未认领（launch pid 死且 > `MAX_LAUNCH_AGE_S`=120s） | 清占位重试；连续 `RETRY_MAX`=3 次 → `failed`（`sched_failed`） |
| spawn 抛异常 | 计数重试；达上限 → `failed`（`sched_failed`） |
| 调度器自身死亡 | 任意入口 `expf ensure-sched` / `expf enqueue` 幂等拉起 |

## 4. 代码更新与重启

editable 安装下，常驻调度器和它拉起的 runner 都使用**进程启动时**加载的代码。
`ensure_scheduler()` 比对源码指纹（`src/exp_framework/**/*.py` 的 mtime/size），
变了就重启调度器（继承旧调度器环境变量）。
