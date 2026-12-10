# exp_framework：标准化内核实验，让你的实验不再乌龙

内核开发有个特点：**补丁改动的代码很少，可变量却很多**。一个补丁往往牵着一串开关，每个开关又有好几种取值，实验就在这些组合里打转。

做过几次就会遇到这些事：

- 测内存回收，**忘了先开 zram**，跑了一晚上，数据是空的。
- 上一个实验开的开关**忘了关**，这次的结果被污染，整批作废。
- 实验脚本、配置、数据文件散在各处，一个月后没人说得清"这份数据是用什么设置跑出来的"。
- 让 AI 帮忙跑实验，它**上一个还没结束就启动了下一个**，两个实验抢同一台设备。

exp_framework 能解决这一切问题。

## 它是什么

一句话：**用一份声明式的配置文件，描述"设备要处于什么状态、跑什么负载、采哪些数据"，框架负责把设备摆成那个状态、跑完、把数据收好，并把"实际设了什么、读回来是什么"记下来。**

- **声明式配置驱动**：开关写在配置里（`sysctl_nodes`、`zram`、`boot_params`、`vendor_hooks`……），框架在每次实验开始时设置并**读回核对**。`sysctl_nodes` 读回的值和配置不一致就直接中止，不会带着错误的状态白跑。每次运行的目录里留着当时用的完整配置（`run_manifest.json`）。
- **插件化**：负载（后端）、采样器、平台、传输都是插件。不想用自带的，写自己的一套，只要暴露一套配置接口就能接入，见 [自己写插件](#自己写插件)。
- **多平台、多设备、一台设备一条队列**：同一台设备上的实验严格先进先出，不会互相抢。Android（adb）、Linux 服务器（ssh）、本机都能当目标。

再加两样，让人和 AI 都省事：

- **标准的命令行接口**：决策交给你（或你的工作流），重复的流程交给命令。AI 不用每次重新拼 `adb shell` 和一堆脚本，也就少了出错的地方。
- **UI 可视化**：看着配置的每个字段改、实时看队列和每个实验的运行状态与审计结果。

框架只做"设置、运行、读回"，**不会在实验结束后帮你还原**：重启设备即复位。这样做是有意的，还原动作本身也会出错，并且会掩盖"实验结束时设备到底是什么状态"。

## 安装

```bash
git clone <本仓库> && cd exp_framework
python3 -m pip install -e .              # 命令行 expf；核心零第三方依赖，Python >= 3.10
python3 -m pip install -e ".[gui]"       # 需要 UI 时再装（PySide6）
```

只有配置里用 **adb 传输**时才需要 `adb` 在 PATH 里；用本机或 ssh 不需要。

## 不接任何设备，先跑通一次

在任意一台 Linux 上，**不需要 root、不需要设备**：

```bash
expf validate examples/01_hello_local/hello.json     # 离线检查：这份配置要干什么、要不要 root
expf run      examples/01_hello_local/hello.json     # 入队 → 运行 → 产物
```

`validate` 会直接告诉你这份配置要不要 root、为什么：

```
  需要 root: 否（只读采样；本机 / ssh 没有 root 或免密 sudo 也能跑）
```

这是一次只读的 10 秒采样：每 2 秒采一次 `vmstat` 和 `buddyinfo`。跑完后运行目录里有：

- `run_manifest.json`：这次运行的完整配置和结果摘要
- `artifacts.json`：目录里每个文件的清单，写着它是谁产出的、属于什么角色
- `vmstat_samples.csv`、`vmstat_raw.txt`、`vmstat_filtered.txt`、`buddyinfo_samples.csv`：采样数据（具体多出哪些文件取决于启用了哪些采样器）

更多例子在 [examples/](examples/)，从本机 hello 到 ssh、安卓、自己写采样器，按编号一路看下去。

## 配置长什么样

一份配置只有几块：

```jsonc
{
  "config_version": 2,
  "config": {
    "exp_ctx":  { "exp_name": "...", "platform": "linux", "serial": "local" },  // 这次实验的身份
    "transport": { "name": "local" },                                           // 怎么到达设备
    "backend":  { "name": "idle", "config": { "duration_s": 10 } },             // 跑什么负载
    "sysctl_nodes": [ { "param": "...", "path": "/proc/sys/vm/...", "expected": "..." } ],  // 要设的开关
    "zram": { ... }, "boot_params": { ... }, "vendor_hooks": { ... }           // 其它开关（都可选）
  },
  "sample_config": { "cycle_sample": { "interval_s": 2 }, "vmstat": {}, "buddyinfo": {} }  // 采什么
}
```

**不用背字段，随时查：**

```bash
expf explain                  # 目录：所有配置键、采样器、后端、平台、传输，每项一句话
expf explain sysctl_nodes     # 某一项的详情：字段、默认值、注意事项
expf explain zram.disksize    # 精确到一个字段
```

`explain` 读的是各插件自己声明的参数，`validate` 的报错、UI 的悬停提示读的也是同一份，三处不会各说各话。

## 日常命令

先用最简单的：

```bash
expf validate  <配置>                      # 离线检查，不碰设备
expf check     <配置> --serial <设备>       # 连上设备只读：读回 sysctl_nodes / boot_params 的当前值，和配置比较
expf run       <配置>                      # 入队并前台跟随一个完整实验，设备忙就排队，日志实时转到前台
expf enqueue   <配置> --serial <设备>       # 只入队，不等
expf status / list / log / cancel         # 看队列、看日志、取消
expf sampling  <配置> light|off|on         # 切采样模式：轻采样 / 不采样 / 全量（调试↔非调试）
```

- **`run`** 适合一次一个实验；**`enqueue`** 适合排一批。设备忙时都会排在后面。
- **`apply`** 写 `vendor_hooks` / `zram` / `sysctl` 节点并读回，然后什么都不跑、不入队（设备上有实验在跑时会拒绝）。
- **`sample`** 取同一份配置，去掉所有会改设备的部分，只启动采样器，前台跟随，`Ctrl-C` 停止并落盘。在没有 root 的机器上也能用。
- 每个子命令的全部选项：[docs/cli.md](docs/cli.md)。

### 采样怎么配

`sample_config` 里每个键是一个采样器，写了就启用。平台自带的采样器开箱可用：

```json
"sample_config": {
  "cycle_sample": { "interval_s": 2 },
  "vmstat":    { "extra_keys": ["thp_fault_alloc"] },
  "buddyinfo": {}
}
```

- `cycle_sample.interval_s` 是周期采样的间隔，所有周期型采样器共用。
- 调试阶段想全采、长测阶段只想留轻量数据时，用 `expf sampling <配置> light|off|on` 切换：
  只改 `sample_config.mode` 一个键，采样器参数不丢。三档语义与“谁算轻量”见
  [docs/spec/sampling.md](docs/spec/sampling.md)。
- `vmstat` 会落两份文本：**`vmstat_raw.txt`**（`/proc/vmstat` 的原始全文）和 **`vmstat_filtered.txt`**（只含声明的键）。CSV 里只留声明的列，保留原始全文是为了事后想看别的指标时不必重跑实验。
  想多看几个键，用 `extra_keys` **追加**到默认键表后面；写 `keys` 是**整表替换**默认的，`expf edit` 遇到这种改法会提醒你。
- 当前内置：`vmstat` `buddyinfo` `pagetypeinfo` `counters` `cpufreq` `thermal` `power` `trace` `simpleperf` `tasktime` `drop_caches` `fragmem` `lock_stat` `migref` `patch_hits` `patch_hits_end`。有的只适用于 Android，不适用的目标会在校验阶段被拒绝并说明原因。

## 自己写插件

框架的四个位置可以换成你自己的：

| 位置 | 作用 | 内置的例子 |
|---|---|---|
| **后端 backend** | 实验里跑的负载（测试用例） | `memstress` `filebench` `kbuild_ra` `readahead` `idle` … |
| **采样器 sampler** | 实验期间采什么数据 | `vmstat` `buddyinfo` `trace` `simpleperf` … |
| **平台 platform** | 这类设备"怎么摆好状态"：写哪些节点、怎么重启 | `pixel` `linux`（私有平台放插件） |
| **传输 transport** | 怎么到达设备：执行命令、传文件、取特权 | `adb` `ssh` `local` |

只要你的东西**暴露一套配置接口**（它接受哪些参数、各自什么含义），框架就能校验它、在 `expf explain` 里列出它、把配置里写的值交给它、把它产生的文件收进实验产物。

**最轻的一种：把一个现成程序包成采样器，不写 Python。** 放一个程序 + 一份 `sampler.json`，声明它的参数，配置里写一行就启用，框架负责启动它、用 `SIGINT` 停止它、收集它写的文件。只要这个程序有命令行选项，把选项声明成参数就够了。完整的可运行例子是 [examples/08](examples/08_sampler_from_a_program/)。

插件的完整规范：[docs/spec/manifest.md](docs/spec/manifest.md)（清单包）、[docs/spec/plugins.md](docs/spec/plugins.md)（Python 插件）、[docs/spec/transport.md](docs/spec/transport.md)。写完用 `expf manifest check <目录>` 检查。

## 改配置、批量生成配置

配置默认放在用户配置集群 `$XDG_CONFIG_HOME/expf/configs/`（`expf configs path` 打印路径）；
`expf run NAME` 不带路径时就在集群里找。仓库不再保存个人配置。

实验变体和基线往往只差两三个值。不用复制整份文件：

```bash
# 以 base.json 为基准，直接写 路径=值。默认只预览，不写文件
expf edit base.json backend.duration_s=60 'sysctl_nodes[param=swappiness].expected=100'
expf edit base.json backend.duration_s=60 -o longer.json      # 满意了另存
expf diff base.json longer.json                               # 看两份差在哪
```

- **有值就改，没有就新增**，不用区分 `--set` 还是 `--append`。路径指向数组时，写单个元素是追加一项（`sysctl_nodes='{…}'`、`vmstat.extra_keys=thp_fault_alloc`），写成 `[...]` 才是整体替换。
- `backend` 里负载的参数可以省掉 `.config`：`backend.duration_s` 就是 `backend.config.duration_s`。
- 列表里的元素**按名字选**（`sysctl_nodes[param=swappiness]`），不按下标。带方括号的路径要加引号。
- 值的类型**按字段声明处理**，改完必须通过校验才写出，核心键（`sysctl_nodes`、`zram` 等）拼错会被拒绝并提示"是不是 'expected'？"。
  没有声明参数表的负载不检查参数名，这一点要自己留意。
- 想明确意图时 `--set`（替换）、`--append`（追加）、`--unset`（删除）仍然可用，删除必须明确写 `--unset`。

要把几个"模式"和几个"取值"交叉成一批，用 **`expf matrix`**：

```bash
# 3 个基础模板 × 3 种压缩算法 = 9 份配置，逐份校验通过才一起写出
expf matrix --base mode_4k.json mode_16k_bypass.json mode_16k_no_bypass.json \
            --axis zram.comp_algorithm=lzo-rle,lz4,zstd --out ./matrix_out
```

一个"模式"要同时改好几个值时，把它写成一份基础模板就行。矩阵不引入新的描述格式，用的就是 `edit` 那套。任何一格不合法，整批都不会写出，也不会入队。写出的 `matrix_manifest.json` 记录了每一格的来源和与基础模板的差异，`expf matrix --from matrix_manifest.json` 能原样复现。

## UI

```bash
expf ui          # 需要 pip install -e ".[gui]"
```

- **测试目标**：顶部三张卡片选 ADB / SSH / 本机，「连接选项」填端口、密钥、密码文件，「测试连接」一键验证。
- **配置**：左边是模板库，中间是配置的每个字段（带勾选"包含/不包含"），底下的「最终 JSON」页是实际会入队的内容。「入队运行」把它交给队列。
- **采样模式**：配置页顶部有 `full` / `light` / `off` 下拉，和 `expf sampling` 命令同一语义；只改 `sample_config.mode`，采样器参数不丢。
- **运行**：看队列和每个实验的状态、日志。
- **审计**：按实验目录查看 `run_manifest.json` 里的状态、样本数、起止时间和结束原因，以及目录里的文件清单（点一个文件预览前 100 行）。

默认快捷键：`Ctrl+1/2/3` 切换配置 / 运行 / 审计，`Ctrl+Enter` 入队运行，`Ctrl+J` 最终 JSON，`Ctrl+B` 模板库，`F5` 重新载入审计，`Ctrl+Shift+R` 恢复默认布局，`Ctrl+,` 首选项。在模板库里 `Ctrl+点击` 一个模板，会用你在首选项里配置的编辑器打开它。部分快捷键可以在首选项里改。

## 给 AI 用：内置的三个 skill

仓库的 [skills/](skills/) 下有三个给 AI 编程助手用的 skill，让它们知道"这类事用 `expf`"，而不是每次从头拼 `adb shell` 和脚本：

| skill | 什么时候用 |
|---|---|
| [expf-run](skills/expf-run/SKILL.md) | 跑实验、入队、看队列和日志、停掉、只采样 |
| [expf-config](skills/expf-config/SKILL.md) | 写配置、改几个键、做对照组或参数矩阵、查字段含义 |
| [expf-extend](skills/expf-extend/SKILL.md) | 接入自己的采样器 / 负载 / 平台 / 传输 |

它们只是提示 AI "这类事优先用 expf"，并告诉它去哪查，不规定操作顺序，也不禁止直接用 `adb` / `ssh`。安装是符号链接（kiro / claude / codex 里已装的工具才会链）：

```bash
python3 scripts/install_skills.py --dry-run     # 先看会做什么
python3 scripts/install_skills.py               # 安装；--uninstall 只移除指向本仓库的链接
```

## 文档

| 想做什么 | 看哪里 |
|---|---|
| 一步步学会用 | [examples/](examples/) |
| 每个命令的全部选项 | [docs/cli.md](docs/cli.md) |
| 为什么这样设计 | [docs/architecture.md](docs/architecture.md) |
| 写插件、清单包、传输 | [docs/spec/](docs/spec/) |
| 一次运行产出的文件 | [docs/spec/artifacts.md](docs/spec/artifacts.md) |
| 文档总目录 | [docs/README.md](docs/README.md) |
| 原始案例：Android 16KB THP 回退实验 | [docs/cases/android_thp_16kb.md](docs/cases/android_thp_16kb.md) |
