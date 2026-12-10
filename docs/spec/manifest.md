# 采样器 / 后端包清单规范（manifest）

> 适用版本：`schema: 1`。权威实现：`src/exp_framework/experiment/manifest.py`；
> 校验命令：`expf manifest check`；编辑器补全：`samplers/manifest.schema.json`、`backends/manifest.schema.json`
> （由 manifest.py 的词汇生成，测试守护一致）。

## 1. 一个包是什么

一个**目录**加一份**清单文件**。清单文件**存在**才算包（显式打标，目录里随手放的脚本不会被误当成包）。

```
samplers/<名>/sampler.json      # 采样器包
backends/<名>/backend.json      # 后端包
```

- **包名 = 目录名**，也是用户在 config 里写的名字。
- 用户的 config 里**只写名字和参数值**，不写包的内部细节。
- 搜索顺序（**跨目录同名是错误：两个包都不加载**并各自报“重名”，不会静默覆盖）：
  1. 仓库内置：`<repo>/samplers/`、`<repo>/backends/`
  2. 用户目录：`$XDG_CONFIG_HOME/expf/samplers/`、`$XDG_CONFIG_HOME/expf/backends/`
  3. 环境变量 `EXPF_PLUGIN_DIRS`（`:` 分隔；其下按 `samplers/`、`backends/` 分子目录）
- 与**内置 Python 采样器/后端同名**的包是错误（报“重名”），不会覆盖内置。

### 最小的包：一个脚本 + 空清单

```
samplers/mytrace/run.sh
samplers/mytrace/sampler.json     ← 0 字节、空白、或 {} 都行
```

```jsonc
// 用户 config
{ "sample_config": { "mytrace": {} } }     // 键存在 = 启用
```

**空清单等于全部取默认值**：`schema: 1`、`runs_on: device`、入口按约定推断、`params` 未声明（透传）。

## 2. 清单字段

所有字段都可省略。**未知字段一律报错**（并提示“是不是 xxx？”），以便当场发现拼写错误。
例外：`$schema`（编辑器用）和任何 `x-` 开头的字段（你自己的注释/元数据）。

| 字段 | 适用 | 默认 | 含义 |
|---|---|---|---|
| `$schema` | 两者 | — | 指向 `manifest.schema.json`，只给编辑器用 |
| `schema` | 两者 | `1` | 清单版本；不认识的版本报错 |
| `description` | 两者 | 包名 | 人读的一句话说明（`manifest check` 会打印） |
| `runs_on` | 两者 | `device` | `device`：程序推到设备上跑（adb）；`host`：在运行 expf 的机器上跑 |
| `requires_root` | 两者 | `true` | 运行时是否需要 root。**没写 = 需要**（宁可多要一次特权，也不要跑到一半才发现读不了）。只有确认普通用户就能读 / 不碰设备的才写 `false`；local / ssh 拿不到 root 时据此决定能不能继续，见 [transport.md「特权按需」](transport.md) |
| `requires_os` | 两者 | 不限 | 这个包只对哪些目标系统有意义，如 `["android"]`。不在其中时 `expf validate` 在**校验阶段**就拒绝，不会跑到一半才发现没有 adb / 对应节点。与 Python 插件的 `requires_os` 同义；内置的 android 专用后端（如 `madvise_pagout`）都声明了 |
| `entry` | 两者 | 推断 | 要运行的程序（相对包目录）。与 `source` 互斥 |
| `source` | 仅采样器 | — | 声明式数据源，见 §4。与 `entry` 互斥 |
| `light` | 仅采样器 | `false` | 声明这个采样器属于轻采样：`sample_config.mode = "light"` 时保留。见 [sampling.md](sampling.md) |
| `params` | 两者 | 未声明 | 参数声明，见 §3 |
| `prepare` / `cleanup` | 仅后端 | — | 钩子脚本（相对包目录），见 §6 |

### 入口推断（`entry` 与 `source` 都没写时）

按顺序找：**与目录同名的文件** → **`run.sh`**。

- 恰好找到一个 → 用它。
- 两个都有 → 报错“入口有歧义”（不猜，请显式写 `entry`）。
- 一个都没有 → 报错“无法推断入口”。
- `entry` 里写的路径不得越出包目录。

## 3. 参数声明 `params`

用 **JSON Schema 的词汇**，外加我们的一个扩展 `flag`。

```json
"params": {
  "interval_s": { "type": "integer", "default": 2, "description": "采样间隔（秒）" },
  "procs":      { "type": "array", "items": { "type": "string" }, "flag": "-p" },
  "mode":       { "type": "string", "enum": ["fast", "full"] },
  "quiet":      { "type": "boolean" },
  "target":     { "type": "string", "required": true }
}
```

**简写**：大多数参数只需要“名字 + 默认值”，类型从默认值推断，可以直接写成 `"interval_s": 2`
（等价于 `{"type": "integer", "default": 2}`）。数组默认值写成 `"keys": ["a", "b"]`；`null` 推断不出类型，
要用完整写法。

| 键 | 含义 |
|---|---|
| `type` | `boolean` / `integer` / `number` / `string` / `array`。省略时若写了 `default` 则从 `default` 推断 |
| `default` | 默认值；必须符合声明的类型/枚举。用户没写就用它 |
| `enum` | 候选值（标量类型）。`array` 的候选值写在 `items.enum` |
| `items` | 仅 `array`：元素类型，`{"type": "...", "enum": [...]}`，元素必须是标量 |
| `description` | 说明（UI 提示、文档、`expf manifest check` 都会显示） |
| `required` | `true` = 用户必须写（与 `default` 互斥：有默认值就不会缺失）。缺了会在 `expf validate`/入队前报错 |
| `flag` | 仅对 `entry` 型有意义：把参数映射成命令行 flag（见下） |

**是否严格校验取决于有没有声明 `params`**：

- **声明了** → 严格：类型、枚举、数组元素类型都校验；**用户写了未声明的键就报错**（并提示近似名）。
- **没声明** → 不校验：`entry` 型把用户的键值原样透传成命令行；`source` 型没有任何消费者，
  所以用户写任何字段都报错。
- `enabled` 是框架保留字（采样器的启用开关），不能在 `params` 里声明。
- **同一套词汇也用于平台和 Python 插件的 `params`**（见 [plugins.md](plugins.md)）：采样器、后端、平台三种插件在 config 里
  “名字 + 参数值”的写法、校验、默认值合并、UI 提示完全一致。
- 暂不支持 `min` / `max`。

### `entry` 型：参数如何变成命令行

用户值（合并默认值之后）按 config 里的书写顺序逐个转成 flag：

| 类型 | 命令行 |
|---|---|
| 标量 | `--名 值`（若声明了 `flag`：`<flag> 值`） |
| `boolean` | `true` → 只带 flag（`--quiet`）；`false` → 不带 |
| `array` | 元素用逗号拼成一个值：`-p a,b`；空数组 → 不带 |
| `null`、`enabled` | 跳过 |

此外程序会收到环境变量：

| 环境变量 | 含义 |
|---|---|
| `EXPF_OUT` | 工作目录。**往这里写的所有文件**在结束时被回收进实验产物 |
| `EXPF_SERIAL` | 设备序列号 |

## 4. 声明式数据源 `source`（仅采样器）

适合“周期读一个内核文件/跑一条命令，结果变成 CSV”——不需要写任何程序。
`source` 可以是一个对象，或对象数组。每个对象**必须且只能**有 `read` / `cmd` / `stream` 之一：

| 判别键 | 含义 | 另需 / 另有 |
|---|---|---|
| `read` | 周期读一个文件（值是路径） | `format`：`kv`（默认，`key value` 或 `key=value` 行）或 `rows`；`rows` 必须给非空字符串数组 `labels` |
| `cmd` | 在采样开始/结束时执行一条命令 | **必须** `stage`：`start` 或 `stop` |
| `stream` | 采样期间持续流式采集一条命令的输出 | — |

所有 source 都**必须**有 `output`：产物文件名，**不得含 `/`**，同一个包内不得重名。

```json
{
  "schema": 1,
  "description": "/proc/vmstat 周期采样",
  "source": { "read": "/proc/vmstat", "output": "vmstat_samples.csv" },
  "params": {
    "interval_s": { "type": "integer" },
    "keys": { "type": "array", "items": { "type": "string" } }
  }
}
```

### 占位符

`read` / `cmd` / `stream` 的值里可以写 `{参数名}`，运行时替换为该参数的值。

- 每个占位符**必须**有对应的 `params` 声明，否则报错。
- shell 自己的 `${x}` 不是占位符（`$` 开头的花括号被忽略）。
- 保留占位符 `{key}`：只能用在 `read` 里，且包必须声明 `keys` 参数；会对 `keys` 的每个元素各展开一次。

### 周期采样与间隔

`read` 型源由框架的周期引擎统一采样（设备端单进程循环）。间隔的优先级：

> 用户给该采样器写的 `interval_s` ＞ 用户写的 `cycle_sample.interval_s`（仅对声明了 `interval_s` 参数的源生效）＞ `default_sample_config.json` ＞ 60 秒

多个 `source` 的包，probe 名为 `<包名>_<序号>`；单个 `source` 就叫包名。

## 5. 采样器包的行为

| 属性 | `source` 型 | `entry` 型 |
|---|---|---|
| 启动顺序 `order` | 70（与内置周期源同组） | 35（在基线快照之前） |
| 启动失败 | 软：记录错误，实验继续 | 软：记录错误，实验继续 |
| 启动后立即退出 | — | **视为启动失败**（启动后等待约 1 秒确认进程还活着），日志位置写进错误 |
| 停止 | 周期引擎统一停 | 先发 `SIGINT`，宽限期后升级 `SIGTERM`，最后 `SIGKILL` |
| 产物 | `<output>`（CSV） | 工作目录下**所有**文件，另有 `stdout.log`、`exit_code` |

- **键存在才启用**：config 的 `sample_config` 里写了包名（哪怕 `{}`）就启用；不写就关闭。
  没有 `enabled: true`。`enabled: false` 可以显式关掉一个已列出的采样器。
- **轻采样**：清单里写 `"light": true` 的采样器，在 `sample_config.mode = "light"` 时仍然启动；
  没声明的本轮关闭（参数保留）。语义见 [sampling.md](sampling.md)。
- 采样器的参数默认值来自 `params.default`。
- `entry` 型采样器收到 `SIGINT` 应当**把缓冲落盘并正常退出**——这是“停止”的约定。
- 停止信号发给**整个进程组**，所以脚本派生的子孙进程也会收到。注意 shell 差异：POSIX 规定非交互 shell 里
  `cmd &` 启动的命令**忽略 `SIGINT`**（dash 如此；Android 的 mksh 实测不会）。即便如此，`SIGINT` 之后的 `SIGTERM` / `SIGKILL`
  升级会兜底，序列走完不会残留——但要优雅收尾的后台子进程请自己 `trap` `TERM`，或不要用 `&`。
- 退出码记录：外层包装对 INT/TERM/HUP 免疫，所以被 `SIGINT`/`SIGTERM` 停止后**仍能记录入口脚本的退出码**；
  只有升级到 `SIGKILL` 时退出码才会丢失（`exit_code` 文件缺失 = 未记录，不是 0）。
- 工作目录残留（进程没杀干净）会在实验结束的残留检查里**报告**，不是静默。

### 进程生命周期（`entry` 型采样器与打包后端共用）

- **入口退出后：组里没有别的成员就立即结束；还有成员最多等 3 秒，到期整组清场。** 入口退出（含被 `SIGINT` 停止）、
  `exit_code` 写完之后，设备端包装每 0.2 秒扫一次进程组里除自己外的存活成员（只用 shell 内建读 `/proc/*/stat`，
  不产生新进程，1A 上约 770 个进程每次约 0.1 秒）：没有 → 立刻结束，自然退出不多等；还有 → 等它们（最多 `GRACE_S` = 3 秒）
  完成落盘，到期仍在就对整个进程组 `kill -s KILL 0`。所以**入口不应该比它的后台子孙先退而不等它们**：
  需要更长收尾就在入口里自己 `wait` 子进程。忽略 `SIGINT` 的后台子孙（见上）也由这一步清掉，不会变成孤儿。
  只有包装确认自己是进程组组长（`setsid`）时才等待和清场，不会误杀调用方。
- **启动前先清扫同名遗留。** 同名包上次的 runner 崩溃/被强杀时，设备上可能还留着它的进程；新一轮 `start` 会先按 pidfile 清扫它再重建工作目录
  （清扫前核对 `/proc/<pid>/cmdline` 确认号码仍属于本包，pid 被无关进程复用时绝不会误杀）。
- **`exit_code` 与“进程已死”同时成立。** `stop()` 返回时 `exit_code` 已可读（host 模式曾有竞态：进程已死但退出码还没写，
  成功的脚本被判成“退出码 None = 失败”）。例外：升级到 `SIGKILL` 时包装也被杀，`exit_code` 缺失（不是 0）。
- host 模式的临时工作目录（`/tmp/expf_xxxx`）在 `collect` 之后删除（进程已死时）；调用顺序是先读退出码/`stop`，后 `collect`。

## 6. 后端包

```
backends/mybench/run.sh
backends/mybench/backend.json
```

```jsonc
{ "backend": { "name": "mybench", "config": { "rounds": 5 } } }   // 用户 config
```

- **`run`**：运行入口程序，**等它结束**。
  - 退出码 `0` → 成功；**非 0 → 实验失败**，错误里带 `stdout.log` 位置。
  - 收到停止请求（Ctrl-C / `expf cancel`）→ 发 `SIGINT`，**这不算失败**。
- **`prepare`**（可选脚本）：在采样启动**之前**运行，非 0 退出码 → 中止实验。
- **`cleanup`**（可选脚本）：实验收尾时运行（run 失败/被停止也会运行）。**非 0 退出码是严重的**：
  实验终态变成 `cleanup_failed`，**设备锁不会释放**（队列在该设备上停住，需要人工确认设备是干净的），
  并写入 `run_manifest.json` 的 `cleanup_errors`。所以 cleanup 脚本应当幂等、尽量不失败。
- 钩子有 600 秒超时（超时或收到停止请求会被 `SIGINT` 打断）。
- 钩子脚本与入口一样拿到 `EXPF_OUT`、`EXPF_SERIAL`；各自有独立的工作子目录（`<名>_prepare`、`<名>_cleanup`）。
- 脚本的 stdout/stderr **实时**转发进 `runner.log`（host 每 0.5 秒、设备端每 2 秒读一次新增的完整行；最后一行没换行的在脚本退出时补上），
  所以 `expf run` 的前台能看到它的进度。不改变 `stdout.log` 的内容，它仍整体回收到产物目录。
- 产物写进 `EXPF_OUT`，实验结束回收；`run_manifest.json` 里记 `backend_exit_code`、`backend_files`、`backend_runs_on`。
- 打包后端没有进度上报，**也没有总时长上限**：看门狗只检查进程存活。脚本死锁或死循环会一直占着设备，
  直到 `expf cancel`（启动时会打印一行提示）。这是已接受的风险；需要上限请在脚本里自己用 `timeout`。

### 后端轮的日志契约（日志即契约）

后端自己管理的轮（例如 `backend.config.rounds`）不需要任何 expf 前缀。每轮结束时打印一行：

```text
round <i>/<N> <ok|FAIL> [key=value]...
```

```text
round1/3 ok   wall=123.4s rc=0
round2/3 FAIL wall=118.0s rc=2 reason=oom
```

- `round` 后的空格可省；**`<i>/<N>` 是关键**，普通的 `round 3 done` 不会被误认。
- 后面的 `key=value` 原样收进 manifest，未知键保留；`round`/`of`/`valid` 是保留键。
- 一行一轮；重复轮次忽略并告警，总轮数不一致时以第一行为准。
- 漏打轮次：`done < planned` 时记 `backend_rounds_missing`。

框架据此在 `run_manifest.json` 里写入与框架轮分开的第二层：

```text
rounds[]                 框架轮（每轮一次 backend.run()）
rounds_done / rounds_valid
backend_rounds[]         后端轮，每项带 framework_round
backend_rounds_planned / done / valid / missing
```

没有打印这一行的后端什么都不变（manifest 里不会出现 `backend_rounds*`）。
- 内置后端 `idle` 什么也不做：给了 `duration_s` 就等那么久，否则一直等到被停止——`expf sample` 用它。

## 7. 一个完整例子

`samplers/swapwatch/swapwatch`（文件名与目录**完全同名、不带后缀** → 自动成为入口；也可以叫 `run.sh`，或在清单里用 `entry` 指定任何文件名）：

```sh
#!/bin/sh
# 用法: swapwatch --interval_s 2
trap 'exit 0' INT            # SIGINT = 停止，干净退出
while true; do
  grep -E 'pswpin|pswpout' /proc/vmstat >> "$EXPF_OUT/swap.txt"
  sleep 2
done
```

`samplers/swapwatch/sampler.json`：

```json
{
  "$schema": "../manifest.schema.json",
  "description": "记录 swap in/out 计数",
  "params": { "interval_s": { "type": "integer", "default": 2 } }
}
```

用户 config：

```json
{ "sample_config": { "swapwatch": { "interval_s": 5 } } }
```

先检查包，再离线看这份 config 会做什么，最后不跑实验、只采样：

```bash
expf manifest check samplers/swapwatch
expf validate my_config.json
expf sample my_config.json --serial <设备> --duration 60
```

## 8. 校验与发现错误

- `expf manifest check [路径…] [--kind sampler|backend]`：逐包加载并打印摘要；不给路径则检查全部标准目录。
  任一包失败退出码为 1。
- 发现阶段单个包加载失败**不会拖垮框架**，但也**不静默**：错误随结果保留，
  **config 用到那个包时**报出具体原因；没用到的坏包不影响其他实验。
- `expf validate` / `expf enqueue` 会校验用户 config 里给包的参数是否符合其 `params` 声明。

## 9. 与内置采样器的关系

内置采样器是 Python 类（`experiment/samplers/`），同样“键存在才启用”、同样把参数默认值放在
自己身上。区别只在**实现形态**：Python 类能处理复杂时序（trace、simpleperf、tasktime 等），
包适合“读文件/跑命令/跑程序”。两者在 config 里写法一致，用户不需要知道哪个是哪种。

内置采样器及其启动顺序：tasktime(10) → trace(20) → simpleperf(30) → lock_stat(40)
→ vmstat 起止快照(50，与 `vmstat` 周期源共用同一个 `vmstat` 键) → power(60)
→ 周期源包(70) → 周期引擎(80) → logcat(90)。`entry` 型包在 35。

`logcat` / crash 检测是例外：**后端有目标包就开**（检测到目标包 crash 会让实验停止，是实验正确性的一部分，
不是可选观测）；是否启用写进 `run_manifest.json` 的 `crash_detection`。

## 10. 平台的设置（`config.platform`）

平台（`pixel`、`linux`，以及你自己加的）和采样器、后端是**同一套契约**：config 里只写名字和参数值，
参数由插件**自己声明**。区别只是平台的名字写在 `config.exp_ctx.platform`（它同时是队列的分片键），
它的设置写在 `config.platform`（扁平对象，没有 `name`/`config` 包装）。

声明就是平台类上的 `params` 类属性，词汇同上：

```python
@register_platform("myboard")
class MyBoard(Platform):
    description = "一句话说明这个平台"
    params = {
        "serial_port": {"type": "string", "required": True, "description": "串口设备，如 /dev/ttyUSB0"},
        "boot_timeout_s": 120,                       # 简写：默认值 120，类型 integer
        "power_cycle": {"type": "boolean", "default": False},
    }
```

注册写 `@register_platform` 时，key 默认由类名派生（`MyBoard` → `my_board`）；公开/稳定平台可以显式写死。
平台还可以声明 `capabilities`（如 `Cap.SELF_BOOT`、`Cap.ADB_LOOPBACK`）和 `default_for`（如 linux 的 `("ssh", "local")`）：
runner / scheduler / UI 只查这些能力，不在通用代码里写平台名。

声明了就严格校验（`expf validate` / 入队前）：未知键（带“是不是 xxx？”）、类型、枚举、缺必填项都会报错——
此前 `config.platform` 是自由对象，`{"cooldwon": true}` 这样拼错的开关会被静默忽略。默认值由框架在构造平台时
补进 `self.cfg`，平台代码读 `self.cfg["boot_timeout_s"]` 即可，不必到处重复写默认值。没有声明（`params` 为 `None`）的
第三方平台仍然透传，不校验。

**内置平台的设置**：

| 平台 | 设置 |
|---|---|
| `pixel` | `cooldown`、`lock_freq`（冷却/锁频开关）；`vendor_boot_dist_dir`、`vendor_boot_dir`（boot_params 不匹配、需要重打包刷机时用） |
| `linux` | 没有设置（`config.platform` 里写任何键都会被报错）；见 [transport.md §8](transport.md) |

**边界**：只有这个平台自己才懂的设置（比如 Pixel 的 `vendor_boot_dist_dir`）写在 `config.platform`，**不要**放进通用的
`exp_ctx`（`exp_ctx` 只允许 `exp_name`、`platform`、`serial`）。
