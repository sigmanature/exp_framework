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
  队列键的 platform 取 `config.exp_ctx.platform`（**必填**，没有默认值）。
- **延时启动**：配置顶层 `"delay"`（秒，或 `"90s"`/`"40m"`/`"1.5h"`），或
  `--delay` 覆盖配置。入队即记 `not_before = 入队时刻 + delay`；延时项在队首时
  会挡住同设备后面的项。格式错误返回 2，不入队。典型用法：内核还在编译时先把
  新配置排进去。
- 默认随后调用 `ensure-sched`；`--no-ensure` 跳过。
- 后台入队、立刻返回。想前台看着它跑（含排队、实时日志、Ctrl-C 处理）用下面的 `expf run`。
- 输出：`queued:<N> exp_id=... run_dir=...`；返回码 0 成功，1 被拒（如重复 exp_id），2 缺 exp_name 或配置校验不通过
  （缺 `config_version: 2`、旧格式字段、`config.backend.name` 未注册、采样器/包参数不合法、
  `rounds`/`precondition.mode` 非法等，不入队；旧格式会提示 `scripts/migrate_sample_config.py`）。

### `expf run <config> [--serial <s>] [--out-base <dir>] [--exp-name <n>] [--delay <t>]`

入队并**前台跟随**一个完整实验（等于 `enqueue` + 一直看着它）。

- 设备忙就排在后面（严格 FIFO），前台打印“前面还有 N 个（运行中 a / 排队 b）”，位置变化时刷新；
  会自己拉起调度器，不用事先启动。配置带 `delay` 时打印“延时启动：HH:MM:SS 之前不会开始”。
- 轮到它之后，日志实时转播到前台。日志**始终**由调度器拉起的 runner 写进 `<run_dir>/runner.log`，前台只是跟随（tail）：
  关掉终端不影响实验，日志也不会丢。打包后端（外部脚本）自己的输出也会实时进这个日志，带 `[设备] 包名| ` 前缀
  （一次最多回显最近 500 行，超出会明说省略了多少，完整输出在该后端的 `stdout.log`）。
- 结束时打印终态与原因、产物目录、日志路径、`run_manifest.json` 摘要；文件多（长实验几百个）时只列顶层文件和各子目录的文件数/大小。
- **Ctrl-C 阶梯**（1 秒内的连按算一次，防止在 runner 收尾那几十秒里乱按直接升级）：

  | 第几次 | 做什么 |
  |---|---|
  | 1 | 只提示，什么都没动 |
  | 2 | 取消**本实验**（排队中直接撤销；运行中发停止信号，runner 收尾落盘）；同时列出第 3 次将清掉哪些实验 |
  | 3 | 清空**本设备**（该平台 + 该序列号）上全部排队和运行中的实验，等价于 `expf clear --platform P --serial S`；本实验已在收尾的不重发信号 |
  | 4 及以后 | 放弃等待，退出前台（实验仍由调度器和 runner 收尾，用 `expf list` 查看） |

- 退出码：`done` 0 / `failed`、`cleanup_failed` 1 / 被取消或放弃等待 130 / 配置无效 2。
- 和 `sample` 的区别：`sample` 把配置改成只采样，Ctrl-C 是两级（第 1 次取消、第 2 次放弃等待），被取消算正常结束（0）。

## 写配置、查含义（不碰设备，不入队）

这些命令只读配置文件或框架自己的声明，永远不连设备、不读队列。

### `expf explain [<名字>] [--json]`

查配置键、采样器、后端、平台、传输的含义、字段、默认值、注意事项。**它不存任何信息**，只把已有的声明（`experiment/schema.py` 里的核心键，
各插件的 `params`）读出来排版；默认值是分层合并后的真实值并标出来自哪一层。

- 不带名字：目录（核心键、采样器、后端、平台、传输，每项一句话）。
- `expf explain sysctl_nodes` / `vmstat` / `linux` / `ssh`：详情（含义、字段表、默认值、注意事项、写法示例、产物）。
- `expf explain zram.disksize` / `vmstat.keys` / `config.zram.disksize`：到字段。拼错字段会给"是不是 xxx？"。
- 同名跨类（极少）时报歧义，用 `sampler:vmstat` / `backend:...` 前缀。
- 没有声明 `params` 的插件会标"（未声明）"，而不是假装没有参数。
- `--json`：结构化输出（给脚本 / AI）。查不到返回 2。

### `expf edit <配置> [路径=值…] [--set 路径=值] [--unset 路径] [--append 路径=值] [-o 输出 | -i] [--force] [--json]`

改配置里的键。**默认只预览**（打印改了什么、不写文件）；`-o 文件` 另存（已存在则拒绝，除非 `--force`）；`-i` 原地改。

- **最短写法：直接写 `路径=值`**，连在配置文件后面，不用写 `--set` / `--append`：

  | 路径上… | 做什么 |
  |---|---|
  | 原来有值（标量、对象键、按名字选中的元素） | 改值 |
  | 原来没有，是对象里的新键 | 新增（拼错的键由写后校验拦住） |
  | 是数组，值是**单个元素**（`sysctl_nodes='{…}'`、`vmstat.extra_keys=thp_fault_alloc`） | 追加一项，并提示一声 |
  | 是数组，值写成 **`[...]`** | 整体替换 |
  | 按名字选元素但没找到（`sysctl_nodes[param=x].expected=1`） | 报错：半截元素缺必填字段过不了校验，请写完整对象 |

  值像数组（`[a,b]`）却不是合法 JSON 时拒绝而不猜：字符串要加引号，写成 `'["a","b"]'`。`[never]` 这类没有逗号、没有引号的写法照常是字符串。
  带方括号的路径要加引号（`'sysctl_nodes[param=x].expected=1'`），否则 zsh 会报 `no matches found`。
  裸的 `路径=值` 要连着写在配置文件后面（`edit base.json a=1 b=2 -o out.json`）；被某个选项隔成两段的第二段会被 argparse 拒绝。
  裸写的操作先于 `--set` / `--unset` / `--append` 执行。
- **backend 的参数可以省掉 `.config`**：`backend.duration_s=60` = `backend.config.duration_s=60`。`backend` 块只有 `name` 和 `config` 两个键，
  第一段不是这两个就一定是负载的参数。负载自己有叫 `name` 或 `config` 的参数时，写完整形式。输出里仍显示完整路径。
- `--set` / `--append` / `--unset` 仍然可用，用来**明确**意图：`--set` 就是替换（对数组写单个值会被校验拒绝），`--append` 就是追加。
- 操作按命令行顺序执行，可以混着写。
- **改完必须通过校验才写出**（和 `expf validate` 同一套）；不通过就拒绝并说清楚，不留半成品。写出用临时文件加重命名，不会写坏原文件。
- 路径写法：`config.zram.disksize`；列表元素按字段选而不是下标：`sysctl_nodes[param=mthp_16k].expected`；
  可省略前缀：`zram.disksize` = `config.zram.disksize`，`vmstat.keys` = `sample_config.vmstat.keys`。路径开头拼错会指出并建议最像的键。
- 值按 JSON 解析，解析不了就是字符串（`1` 整数、`true` 布尔、`"1"` 字符串、`[never]` 字符串）。字段声明是字符串时，写 `expected=1` 会
  自动按 `"1"` 处理并提示一声。
- `--set` 不会新增列表元素（选择器匹配不到是错误）；`--unset` 删不存在的东西也是错误，不静默。
- 往一个原本没写、但默认层有值的数组里写（如 `vmstat.keys`）会警告"整表替换默认值"，并指向 `extra_keys`。
- 退出码：0 成功；2 路径错 / 校验不过 / 无法写出。

### `expf diff <a> <b> [--json]`

比较两份配置，只列差异。列表元素按 `param` 命名（在前面插入一项不会让后面全显示成变了）；标量数组（如 `vmstat.keys`）只给增减，不展开几百项。
退出码同 `diff(1)`：0 相同 / 1 有差异 / 2 读不了。

### `expf matrix --base <模板>… --axis <路径=值1,值2>… [选项]`

以基础模板为起点乘上若干个轴，批量生成实验配置。**不引入新的描述文件**：一个名字要同时改好几个值（madvise 的 `mode`）用多个基础模板表达。

- 展开顺序：基础模板在最外层，其后各轴按给出的顺序，最后一个轴变化最快。
- **整批先全部校验**，一份不合格就一份都不写、一份都不入队（报告是哪一格、什么原因）。
- 默认只预览；`--out 目录` 写 `configs/NN_*.json` 和 `matrix_manifest.json`（目录不许在 `/tmp` 下）；`--enqueue` 才整批入队
  （需要 `--serial` 和 `--out`），批次名用 `--batch`，记在队列项的 `session` 里。
- `--set 路径=值` 对所有格子设公共值；`--skip 轴=值,轴=值` 排除某个组合（轴用路径的最后一段键名）；`--name` / `--exp-name` 命名模板，
  占位符 `{base}` `{n}` `{axes}` 和各轴的键名。
- `matrix_manifest.json` 记每格的坐标、与基础的差异、框架 commit、基础模板哈希和完整参数；`expf matrix --from matrix_manifest.json`
  原样复现。
- 退出码：0 成功；1 入队被拒（已入队的保留）；2 参数 / 校验有问题。

## 不跑实验的模式

这四个模式都不依赖“跑一个完整实验”。理念一致：**越透明越好，成功项也逐条打印，禁止静默**。
退出码：`0` 全部 OK / `1` 有不一致或运行失败 / `2` 配置无效或无法执行。
`--serial` 缺省取配置里的 `exp_ctx.serial`。（`run` 同理。）

### `expf validate <config>`

离线形状校验（不连设备、不入队），通过后打印这份配置**实际会做什么**：后端与参数、平台与设置、**是否需要 root 及原因**、引用的补丁能否找到、
rounds / precondition、`vendor_hooks`（每个模块的目标状态与参数个数）、`sysctl_nodes` / `boot_params` 数量，以及启用 / 未启用的采样器和它们合并后的参数。

### `expf check <config> [--serial <s>]`

设备**只读**检查：**绝不写节点、绝不刷机**，全量回读、全量打印。

- `vendor_hooks`（见 [spec/vendor_hooks.md](spec/vendor_hooks.md)）：对比每个模块当前的加载状态与参数值；期望卸载而模块是 `[permanent]` / 被占用时**提前**说明“卸不掉”。不加载、不卸载、不写参数。
- `sysctl_nodes`：逐项回读并与期望比较（期望值写 `[never]` 这种带方括号的，按“当前选中项”比较）。
- `boot_params`：调用平台的只读 `check_boot_params`（Pixel 读设备上的值；Cuttlefish 读 `/proc/cmdline`），**不匹配也不重打包、不刷机**。
- 采样器前置条件：`vmstat` 的 keys 在设备 `/proc/vmstat` 里是否存在、`tasktime` 的进程是否在跑、`trace` 的事件是否存在。
- 设备上有 running 实验时只打印提示，照常只读检查。
- 需要 root 才能读的节点：取不到 root 返回 2。

### `expf apply <config> [--serial <s>] [--boot-params]`

把配置里的 `vendor_hooks`（加载/卸载模块、写模块参数）、`zram`、`sysctl_nodes` 写到设备并**逐项回读**，然后什么都不跑。执行顺序同 runner：vendor_hooks → zram → sysctl_nodes；**不还原**。

- **不入队**，没有 `--force`，没有 `--dry-run`（只读预览用 `check`）。
- 设备上有 **running** 的实验就**拒绝**（返回 1，不写任何节点）——写节点会污染它的变量。只有 queued 的不拦。
- `--boot-params`（别名 `--bootarg`）才处理 `boot_params`，**原样执行平台的逻辑**：Pixel 不匹配会重打包、刷机、重启；
  顺序是先 boot_params、再 sysctl 节点。不加这个选项就不碰 boot_params。
- 锁频等就是普通 sysfs 节点，写进 `sysctl_nodes` 即可；不会触发平台的 `lock_freq` 大包（停 framework、`setenforce 0` 等）。
- 与 runner 每轮的 sysctl 自检共用同一个入口（`sysctl_util.apply`），行为一致。

### `expf sample <config> [--serial <s>] [--duration <秒>]`

只启动采样器，不跑工作负载。走队列（占用设备要互斥）+ 内置 `idle` 后端，前台跟随。

- 把配置派生成“只采样”：后端换成 `idle`，剥掉 `sysctl_nodes`、`boot_params`、`precondition`、`platform` 设置、`rounds`、`zram` 和 `vendor_hooks`；`sample_config` 原样保留。没有启用任何采样器 → 返回 2。
- 不给 `--duration` 就一直采到 **Ctrl-C**；Ctrl-C 等价于 `expf cancel`，随后等采样器停止并落盘；再按一次 Ctrl-C 放弃等待（退出码 130）。
- 前台转播 runner 日志；结束打印终态、产物目录与文件、产物索引（`artifacts.json`，见 [spec/artifacts.md](spec/artifacts.md)）、manifest 摘要。

### `expf sampling <config> [full|light|off|on] [--dry-run]`

查看 / 切换一份配置的**采样模式**。只改配置文件，不连设备、不入队。

- 不给模式：打印当前模式，以及这份配置实际会启动哪些采样器。
- `light`：只保留声明 `light: true` 的采样器，并固定保留 `vmstat`；`off`：整轮不采样；
  `on`（= `full`）：按配置启用列出的全部采样器。
- 只改 `sample_config.mode` 一个键；采样器的键和参数原样保留，切回 `full` 即恢复。
  老配置的 `sample_config.enabled: false` 会被换成 `mode`（两者同时存在时 `enabled` 优先，会盖住 `mode`）。
- 校验不通过不写文件。`--dry-run` 只预览。
- 已入队 / 正在跑的实验读的是入队时的配置快照，不受影响；下一次 `enqueue` 才用新值。
- 三档语义与“谁算轻采样”见 [spec/sampling.md](spec/sampling.md)。

### `expf config list|get|set|unset|test-open`

共享偏好（`~/.config/expf/preferences.json`，expf CLI 与 UI 共用）。分层：默认 < 用户文件 < 环境变量 < 命令行 `expf -c KEY=VALUE`；
`list --show-origin` 逐项标来源。编辑器命令是不经 shell 的模板（`{file}` `{line}` `{dir}`），`test-open` 真的打开一次并说明运行了什么。
全部说明见 [spec/preferences.md](spec/preferences.md)。

### `expf manifest check [<路径>...] [--kind sampler|backend|platform|transport]`

校验插件：清单型采样器/后端包（规范见 [spec/manifest.md](spec/manifest.md)）和单文件 Python 插件（平台/后端/采样器，
规范见 [spec/plugins.md](spec/plugins.md)）。路径可以是单个包目录、包的根目录或一个 `.py` 文件；不给路径检查全部标准目录。
逐项打印 OK/FAIL（成功项也打印）与摘要；任一项失败返回 1。

## 查询（只读，无副作用）

| 命令 | 作用 |
|---|---|
| `expf devices [--json]` | 列出 `adb devices -l`，按 product 推断平台（只读） |
| `expf status [--serial <s>] [--platform <p>] [--json]` | 每个设备一行状态摘要（running/queued 数/心跳）；不给 `--platform` 时按设备 product 推断 |
| `expf list [--serial <s>] [--platform <p>] [--all] [--archived] [--json]` | run 项表格；默认仅 `queued`/`running`，`--all` 含 cursor 里的终态（末尾提示另有多少条已归档）；`--archived` 只看已滚动归档到 history 的更早终态项；延时项 STATE 显示 `queued(delay 25m)` |
| `expf peek [--serial <s>] [--platform <p>] [--json]` | 队首 `queued` 项（下一个会跑的）；不给 `--serial` 列出每个队列的队首 |
| `expf wait <exp_id>... [--serial <s>] [--poll-s 10] [--timeout 0] [--json] [-n 5]` | 阻塞到这些实验**全部进入终态**（不是"设备空闲"）。每条完成时打印：耗时、框架轮/后端轮有效数、样本数；失败时附 reason 和 `runner.log` 最后 N 行。返回码：0 全部成功 / 1 超时 / 2 找不到 exp_id / 3 有实验未成功 |
| `expf wait-free --serial <s> [--platform <p>] [--poll-s 5] [--timeout 3600]` | 阻塞直到设备无 `running`；输出 `{"free": bool}`，空闲返回 0，超时返回 1 |

## 调度器

| 命令 | 作用 |
|---|---|
| `expf sched [--poll-s 5]` | 前台运行调度器（调试用；常规用 ensure-sched） |
| `expf ensure-sched` | 幂等确保调度器在后台运行（代码更新由调度器自己原地重启处理，见 [queue/scheduler.md](queue/scheduler.md) §4）。输出 `{"running": bool}` |

## GUI

| 命令 | 作用 |
|---|---|
| `expf ui [...]` | 本地 Qt 看板（需 `pip install "exp-framework[gui]"`），参数原样透传（如 `--screenshot x.png`、`--force-preflight`） |

## 停止 / 清空

两个命令共用 `queue_control.stop_item`（GUI 停止按钮也是）：
`queued` 项直接撤销为 `stopped`（`user_stop`），其余项相对顺序不变；
`running` 项向 runner 发 `SIGTERM`，由 runner 完成设备清理后自己落
`stopped`（`signal`）；终态项不动。发信号前校验 pid 的 cmdline 确实是
runner，防 pid 复用误杀。

### `expf cancel <exp_id> [<exp_id> ...]`

停止指定项（不论 queued 还是 running）。每个 exp_id 输出一行动作：
`cancelled` / `signaled:<pid>` / `skip:<原因>` / `error:<原因>`；
有 error 返回 1。对已结束并被归档出 cursor 的实验，输出 `error:already-finished-and-archived(…)`（而不是含糊的 `not-found`）。

### `expf move <exp_id> [<exp_id> ...] [--head | --tail | --before <exp_id> | --after <exp_id> | --index N]`

调整 **queued** 实验在队列里的位置，默认移到队头。典型场景：队首是几小时后的
延时任务，新实验需要插到它前面先跑（延时项占位且调度器不越过它）。

```text
expf move exp-20261106_1802                 # 移到队头
expf move exp-a --before exp-b              # 插到 exp-b 之前
expf move exp-a --after exp-b               # 插到 exp-b 之后
expf move exp-a --index 2                   # queued 序列第 3 位（0-based）
expf move exp-a --tail                      # 移到队尾
```

只允许移动 queued 项：running 不能调位置，终态不能复活。移动后按新顺序重排
这些 queued 项的 `submitted_at`（只影响 `expf list` 展示的排队时间，调度用的是
`runs[]` 顺序），所以显示顺序与实际执行顺序一致。输出
`ok:moved-to-<position>(index=N)` / `rejected:<原因>`；有 rejected 返回 1。

### `expf start-now <exp_id> [<exp_id> ...]`

延时项立即执行：清空 `not_before`。不插队——它仍按自己的队列位置等前面的项。
输出 `started` / `not-delayed` / `error:<原因>`；有 error 返回 1。GUI「立即执行」
按钮做同样的事。

### `expf clear (--serial <s> | --platform <p> | --all) [--wait [--timeout 300]] [--json]`

全部停掉：范围内所有 queued 撤销、所有 running 停止。必须显式给范围
（不给返回 2）。先撤 queued 再停 running，防止 runner 收尾后调度器拉起下一个。
`--wait` 阻塞到被停止的设备无 `running`（每设备 `--timeout` 秒），
超时返回 1。
