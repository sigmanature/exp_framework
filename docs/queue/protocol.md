# 队列数据契约（run_cursor v2）

> 本文件是 exp_framework 实验队列的**对外契约**。任何消费者（GUI、CLI、
> agent 脚本、人）读取集群状态的依据都在这里；字段改动必须同步本文件
> 并视为破坏性变更。
>
> 状态机见 [state-machine.md](state-machine.md)，调度器见
> [scheduler.md](scheduler.md)，命令见 [../cli.md](../cli.md)。

## 1. 文件布局

| 文件 | 内容 | 写入方 |
|---|---|---|
| `~/.worklog/run_cursor.json` | 队列/状态索引（小而快） | 仅 exp_lock API |
| `~/.worklog/run_specs/<exp_id>.json` | 运行配方（完整 input_config + out_base） | enqueue 时写一次 |
| `~/.worklog/run_cursor_history.json` | 终态项归档（`{"archived": [{"key": "platform:device", …run 项}]}`，追加写；调度器每拍滚动，每设备 cursor 保留最近 20 个终态项） | scheduler → `exp_lock_archive`；读取：`exp_lock.read_history()` / `expf list --archived` |

env 覆盖：`EXP_CURSOR_FILE` / `EXP_SPEC_ROOT` / `EXP_HISTORY_FILE`
（单测/迁移干跑；默认如上）。

## 2. 权威状态：entries

```
{ "version": 2,
  "entries": { "<platform>:<device>": {
      "platform": "...", "device": "...",
      "runs": [ <run_item> ... ] } } }
```

`runs[]` 按 `submitted_at` 升序 = 入队序（FIFO）。

## 3. run_item 字段（稳定的，只增不删不改名）

| 字段 | 类型 | 含义 |
|---|---|---|
| exp_id | str | 唯一标识（= run 目录名） |
| state | enum | queued / running / done / failed / stopped / cleanup_failed（语义见 state-machine.md） |
| out_base | path | 输出根目录 |
| run_dir | path | 输出目录（= out_base/exp_id，入队即可推得） |
| config_path | path | run_specs/<exp_id>.json 路径（调度器 spawn 用） |
| session_id / agent_tool / tmux_session | str | 提交来源身份（可空） |
| pid | int | runner 进程 pid（running 时） |
| claimed_at / heartbeat_ts | ts | 开始时间 / 存活心跳 |
| progress_ts / progress_detail | ts / str | 进展心跳 / 进展摘要（如 "cycle=5/15"） |
| launch_pid / launch_ts | int / ts | 调度器 spawn 占位（防重复起），claim 后清空 |
| submitted_at / finished_at | ts | 入队 / 终态时间 |
| not_before | ts \| null | 延时启动：此时刻前不被调度（入队时 = 入队时刻 + delay）；null = 不延时 |
| outcome | obj | 终态病历（见下） |

内部字段（外部不得依赖）一律 `_` 前缀。

## 4. outcome（L3 病历）

```
outcome = {
  "reason_code":  enum,   # ok|user_stop|launch_gate|progress_timeout|
                          # device_lost|crash|signal|cleanup_failed|sched_failed|
                          # config_invalid
  "reason_detail": str,   # 模板：{code}: stalled {d}s at {detail}; see {path}
  "duration_s":    float?,
  "progress_last": {ts, detail},   # 停滞前最后的进展快照
  "run_dir":       path,
  "key_artifacts": [relpath...],   # 最相关证据（相对 run_dir）
}
```

`reason_detail` 摘要模板（已确认）：
`{code}: stalled {duration}s at {progress_last.detail}; see {key_artifacts[0]}`

## 5. 只读查询契约（@readonly_contract）

以下函数是外部消费者的唯一只读通道，承诺**纯读、无副作用、形状稳定**：

| 函数 | 返回 | 用途 |
|---|---|---|
| exp_lock_get(platform, device) | entry dict \| None | 单设备全貌 |
| exp_lock_peek(platform, device) | 队首 queued item \| None | 下一个该跑谁 |
| exp_lock_list() | {version, entries} | 全表 |
| exp_lock_iter_runs(platform?, device?, states?) | 扁平 run 行列表（带 platform/device） | 全局视图 |
| exp_lock_status(platform, device) | 人读字符串 | 快速看一眼 |
| exp_lock_status_all(platform?) | 人读字符串列表 | 全局状态 |
| exp_lock_poll_until_free(...) | bool | 等设备空闲 |

代码可检测：`fn.__readonly_contract__ == True`。
读取不产生任何写副作用；字段只增不删不改名（破坏性变更需升级
`version` 并同步本文档）。

## 6. 生命周期（谁在什么时候写什么）

1. **enqueue**（CLI/GUI）：写 run_specs + cursor 落 queued 项。
2. **scheduler**：队首 queued → spawn runner（`--claim-key <platform:device>`）
   → 盖印 `launch_pid/launch_ts`。
3. **runner**：`exp_lock_claim_head_stamped`（印记匹配的队首 → running，
   写 pid/claimed_at/heartbeat_ts，清 launch_*）。
4. **RunMonitor**（runner 内）：每 tick 续 heartbeat_ts；backend.progress()
   推进则刷 progress_ts/detail；停滞超时 → outcome=progress_timeout →
   STOP → grace → force_kill_device → stop_event。
5. **收尾**（runner）：终态 state + outcome → cursor 项 +
   `run_dir/state/outcome.json`。
