# 队列项状态机

队列键 = `(platform, device)`。每个键下是一个按入队序（`submitted_at`）排列的
run 项列表，每项独立走下面的状态机。数据格式见 [protocol.md](protocol.md)。

## 1. 状态

| state | 类别 | 含义 |
|---|---|---|
| `queued` | 活跃 | 运行意图已落盘，等待调度器拉起 |
| `running` | 活跃 | runner 已认领，正在执行 |
| `done` | 终态 | 正常跑完且设备清理干净 |
| `stopped` | 终态 | 主动停止（用户撤队 / 信号停止），无异常 |
| `failed` | 终态 | 故障：异常、看门狗超时、设备丢失、调度失败 |
| `cleanup_failed` | 终态 | 跑完但设备清理失败/有残留，需人工确认设备干净 |

**state 回答「结局属于哪类」，`outcome.reason_code` 回答「具体为什么」**，
两层独立。例如 SIGTERM 停止 = `stopped` + `signal`；看门狗停滞 =
`failed` + `progress_timeout`。

## 2. 迁移

```
            enqueue
               │
               ▼
   cancel ┌─────────┐  scheduler stamp + spawn
 ┌────────│ queued  │──────────────┐
 │        └─────────┘              ▼
 │             │ 重试超限     ┌─────────┐
 │             ▼             │ running │
 │          failed           └─────────┘
 │     (sched_failed)            │ runner 收尾 / 调度器自愈
 ▼                               ▼
stopped              done | stopped | failed | cleanup_failed
(user_stop)
```

| 迁移 | 触发者 | API | reason_code |
|---|---|---|---|
| ∅ → queued | CLI/GUI 入队 | `exp_lock_enqueue` | — |
| queued → running | runner 启动认领（仅队首、印记匹配） | `exp_lock_claim_head_stamped` | — |
| queued → stopped | 用户撤队（`expf cancel/clear`、GUI） | `exp_lock_cancel` | `user_stop` |
| queued → failed | 调度器 spawn 连续失败 `RETRY_MAX` 次 | `exp_lock_release` | `sched_failed` |
| queued → failed | runner 认领前配置校验不过（只处理调度器给本进程盖了印记的项；从未 running，不占设备） | `RunSession.release` | `config_invalid` |
| running → done | runner 收尾：无异常、未停止、清理干净 | `RunSession.release` | `ok` |
| running → stopped | runner 收尾：收到停止信号（`expf cancel/clear`、GUI、手动 kill）、无异常、清理干净 | `RunSession.release` | `user_stop` / `signal` |
| running → failed | runner 收尾：异常，或非主动停止（看门狗） | `RunSession.release` | `crash` / `progress_timeout` / … |
| running → failed | runner 收尾：设备离线 | `RunSession.release` | `device_lost` |
| running → failed | 调度器自愈：runner pid 死且心跳陈旧 | `exp_lock_release` | `device_lost` |
| running → cleanup_failed | runner 收尾：设备在线但清理失败/残留 | `exp_lock_mark_cleanup_failed` | `cleanup_failed` |
| cleanup_failed → failed | 人工确认设备干净后放行 | `exp_lock_clean` | `cleanup_failed`（detail 带 `manual_clean:`） |

runner 收尾终态判定（`runner._terminal_state`，按优先级）：

1. 设备离线 → `failed`（`device_lost`）
2. 设备在线但清理失败/残留 → `cleanup_failed`
3. 有异常 → `failed`
4. 已停止且 `reason_code ∈ {user_stop, signal}` → `stopped`；其他停止 → `failed`
5. 否则 → `done`

`run_manifest.json` 的 `status` 与锁终态同口径（`done` 记为 `finished`）。

### 延时（not_before）

延时不是单独的状态：项仍是 `queued`，只是带 `not_before`。它照常占据自己的
队列位置——在队首时调度器**不拉起它，也不越过它**拉起后面的项（严格 FIFO 不变）。
到点或 `expf start-now` / GUI「立即执行」清空 `not_before` 后，按正常流程被拉起。
延时从**入队时刻**起算，不是从轮到它时起算。

## 3. 不变量

- 同一队列键同时 **≤1 个 `running`**。
- **严格 FIFO**：只有队首 `queued` 可被认领；撤队（cancel）不改变其余项的相对顺序。
- 异键之间无串行依赖，可同一拍并行启动。
- 认领身份由印记绑定：调度器把 spawn 出的子进程 pid 写进队首 `launch_pid`，
  runner 只认领 `launch_pid == 自身 pid` 的项。
- 终态不可再迁移（`cleanup_failed → failed` 的人工放行除外）。
- 终态项不删除，按设备滚动归档到 history：**调度器每拍**对每个设备检查，终态项（`done`/`failed`/`stopped`/`cleanup_failed`）
  超过 20 个（`scheduler.ARCHIVE_KEEP`）就把最早的移入 `run_cursor_history.json`；`queued`/`running` 永不归档。
  归档失败（如历史文件损坏）只记入调度器日志（`archive failed: …`），不影响排队；损坏的历史文件不会被覆盖。
  已归档的项在 cursor 里查不到：`expf list --archived` 看历史，`expf cancel/start-now` 对它们会明说“已结束并归档”。

## 4. 已知问题

- `cleanup_failed` 设计上应阻塞该设备的后续队列（设备可能不干净），
  但调度器目前只看 `running`，不会因 `cleanup_failed` 停止放行下一个 `queued`。
