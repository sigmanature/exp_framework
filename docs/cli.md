# expf 命令参考

`expf` 是框架唯一的对外命令（`pyproject.toml` → `exp_framework.cli:main`）。
等价调用：`python3 -m exp_framework.cli <子命令>`。
状态语义见 [queue/state-machine.md](queue/state-machine.md)，
`--json` 输出的字段见 [queue/protocol.md](queue/protocol.md)。

约定：
- 查询类命令不给 `--serial` 时看全局（所有队列）；默认人类可读表格，
  `--json` 输出结构化 JSON（形状稳定，供脚本/agent 解析）。
- `--platform` 缺省时，需要精确定位单设备的命令按 `pixel` 处理。

## 入队

### `expf enqueue`

把一个实验加入设备队列尾部。

```
expf enqueue --config <path> --serial <s> [--out-base <dir>] [--exp-name <n>]
             [--session <id>] [--agent-tool <name>] [--delay <t>] [--no-ensure]
```

- 生成 `exp_id = <exp_name>_<YYYYmmdd_HHMMSS>`（`exp_name` 取
  `config.exp_ctx.exp_name`，缺省用 `--exp-name`）。
- 写 `run_specs/<exp_id>.json`（完整配置快照）+ cursor 落 `queued` 项。
  队列键的 platform 取 `config.exp_ctx.platform`（缺省 `pixel`）。
- **延时启动**：配置顶层 `"delay"`（秒，或 `"90s"`/`"40m"`/`"1.5h"`），或
  `--delay` 覆盖配置。入队即记 `not_before = 入队时刻 + delay`；延时项在队首时
  会挡住同设备后面的项。格式错误返回 2，不入队。典型用法：内核还在编译时先把
  新配置排进去。
- 默认随后调用 `ensure-sched`；`--no-ensure` 跳过。
- 输出：`queued:<N> exp_id=... run_dir=...`；返回码 0 成功，1 被拒（如重复 exp_id），2 缺 exp_name。

## 查询（只读，无副作用）

| 命令 | 作用 |
|---|---|
| `expf status [--serial <s>] [--platform <p>] [--json]` | 每个设备一行状态摘要（running/queued 数/心跳） |
| `expf list [--serial <s>] [--platform <p>] [--all] [--json]` | run 项表格；默认仅 `queued`/`running`，`--all` 含终态；延时项 STATE 显示 `queued(delay 25m)` |
| `expf peek [--serial <s>] [--platform <p>] [--json]` | 队首 `queued` 项（下一个会跑的）；不给 `--serial` 列出每个队列的队首 |
| `expf wait-free --serial <s> [--platform <p>] [--poll-s 5] [--timeout 3600]` | 阻塞直到设备无 `running`；输出 `{"free": bool}`，空闲返回 0，超时返回 1 |

## 调度器

| 命令 | 作用 |
|---|---|
| `expf sched [--poll-s 5]` | 前台运行调度器（调试用；常规用 ensure-sched） |
| `expf ensure-sched` | 幂等确保调度器在后台运行（代码更新由调度器自己原地重启处理，见 [queue/scheduler.md](queue/scheduler.md) §4）。输出 `{"running": bool}` |

## GUI

| 命令 | 作用 |
|---|---|
| `expf ui [...]` | 本地 Qt 看板（需 `pip install "exp-framework[gui]"`），参数原样透传（如 `--screenshot x.png`） |

## 停止 / 清空

两个命令共用 `queue_control.stop_item`（GUI 停止按钮也是）：
`queued` 项直接撤销为 `stopped`（`user_stop`），其余项相对顺序不变；
`running` 项向 runner 发 `SIGTERM`，由 runner 完成设备清理后自己落
`stopped`（`signal`）；终态项不动。发信号前校验 pid 的 cmdline 确实是
runner，防 pid 复用误杀。

### `expf cancel <exp_id> [<exp_id> ...]`

停止指定项（不论 queued 还是 running）。每个 exp_id 输出一行动作：
`cancelled` / `signaled:<pid>` / `skip:<原因>` / `error:<原因>`；
有 error 返回 1。

### `expf start-now <exp_id> [<exp_id> ...]`

延时项立即执行：清空 `not_before`。不插队——它仍按自己的队列位置等前面的项。
输出 `started` / `not-delayed` / `error:<原因>`；有 error 返回 1。GUI「立即执行」
按钮做同样的事。

### `expf clear (--serial <s> | --platform <p> | --all) [--wait [--timeout 300]] [--json]`

全部停掉：范围内所有 queued 撤销、所有 running 停止。必须显式给范围
（不给返回 2）。先撤 queued 再停 running，防止 runner 收尾后调度器拉起下一个。
`--wait` 阻塞到被停止的设备无 `running`（每设备 `--timeout` 秒），
超时返回 1。
