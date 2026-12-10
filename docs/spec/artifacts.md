# 产物目录契约与 `artifacts.json`

一次运行的所有产物都在它的运行目录（`run_dir`）里。每次运行**结束时**，框架往里写一个索引文件
`artifacts.json`：目录里每个文件是什么角色、谁产出的。看目录的人、agent、脚本读它，不用再靠文件名猜。

## 1. 目录布局

```
<run_dir>/
├── run_manifest.json        # 输入配置 + 运行记录（终态 status/stop_reason 在结束时写入）
├── runner.log               # runner 全部输出（`expf run` 前台看到的就是它的 tail）
├── device_prepare_log.txt   # 平台准备设备的日志（pixel）
├── state/                   # exit_code、outcome.json、stop_reason.json（终态证据）
├── patches/                 # 配置里 patch 字段引用的补丁文件的快照（只有引用了才有这个目录）
├── <后端名>/                 # 后端自己的产物（memstress/ frag_ab/ …）
├── <采样器产物>              # vmstat_samples.csv、odpm_*.txt、logcat_*.txt …
├── artifacts.json           # 本文说的索引——整个运行最后写的文件
└── round_1/ round_2/ …      # 多轮实验：每轮一个目录，内容布局同上（不含 state/ 和 runner.log）
```

单轮实验（`rounds` 缺省）没有 `round_N/` 这一层，文件直接在根下。

## 2. 索引格式

```json
{
  "version": 1,
  "generated_at": 1790000000,
  "counts": {"files": 100, "by_role": {"sample": 48, "result": 21, "...": 0}, "unclassified": 0},
  "files": [
    {"path": "round_1/vmstat_samples.csv", "size": 4096, "kind": "csv",
     "role": "sample", "producer": "sampler:vmstat", "round": 1}
  ]
}
```

| 字段 | 含义 |
|---|---|
| `path` | 相对 `run_dir` 的路径（`/` 分隔） |
| `size` | 字节数 |
| `kind` | 文件格式，按后缀判断：`csv` `tsv` `json` `jsonl` `markdown` `text`（含 `.log`、无后缀）`shell` `python` `binary` `image` `html`，认不出是 `unknown` |
| `role` | 角色，见下表；没有声明者是 `other` |
| `producer` | 产出者：`framework` / `platform:<名>` / `backend:<名>` / `sampler:<名>`；没有声明者是 `null` |
| `round` | 多轮实验的轮次（`round_N/` 下的文件），否则 `null` |

**角色**（固定词汇）：

| 角色 | 含义 |
|---|---|
| `config` | 这次运行的输入与参数（`run_manifest.json`、解析出的活动列表…） |
| `sample` | 采样器/后端抓回来的原始数据（时间序列、trace、logcat…） |
| `result` | 算出来的结果（`summary.md`、`derived.csv`、各种 delta/timing 汇总） |
| `log` | 给人看的过程日志（`runner.log`、设备准备日志、脚本自己的日志） |
| `evidence` | 说明“发生了什么”的证据（退出码、outcome、崩溃签名、卡死快照） |
| `script` | 框架生成并推到设备/主机上执行的脚本（留档复现用） |
| `other` | **没有任何声明者认领**的文件 |

## 3. 什么时候写、读者要注意什么

- 在 runner 收尾的**最后一步**写（晚于放锁、晚于 `state/*` 和终态 `run_manifest.json`），所以索引里有终态文件，
  代价是：队列游标显示终态时，索引可能还差几十毫秒才出现。`expf run` 的结尾摘要会为此短等一下（≤3 秒）。
- 写入是原子的（临时文件 + rename），读者不会读到半个文件。
- 索引**不列自己**。写索引失败只是收尾告警，不影响运行终态。
- **没有索引的运行**：runner 被 `kill -9`/断电、或本功能之前的旧运行。读者要回退到自己扫描目录。
  旧运行目录可以用 `exp_framework.experiment.artifacts.build_index(run_dir)` 现算一份（同样的声明，同样的结果）。
- 索引是“运行结束那一刻目录里有什么”的快照；之后别人往目录里加的文件（比如事后跑分析脚本写的
  `kswapd_analysis.json`）不在里面，重新生成会把它列成 `other`。

## 4. 谁产出什么：`outputs` 声明

谁写文件，谁声明。声明是插件类上的 `outputs` 类属性：`{匹配模式: 角色}`。

```python
class MySamp(Sampler):
    name = config_key = "mysamp"
    outputs = {"mysamp_*.csv": "sample", "mysamp_report.md": "result"}
```

- 模式相对“一轮的目录”：多轮实验的 `round_N/` 前缀先剥掉再匹配，所以不用写 `round_*/`。
- 用 fnmatch 语法（`*` 可以跨目录）。多个声明匹配同一个文件时，**字面量字符最多的（最具体的）赢**：
  `memstress/hang_snapshot.log`（evidence）胜过 `memstress/*.log`（log）胜过 `memstress/*`（result）。
- 角色必须是上表前六个之一（`other` 不能声明）；写错在**注册时**就报错，不会拖到某次实验结束。
- 后端不用声明自己的产物目录：`<后端名>/*` 默认归 `result`；`outputs` 里更具体的声明优先。
- 清单型包不用写 `outputs`：source 型采样器的每个 `output` 文件自动归 `sample`；entry 型采样器的
  `<包名>/*` 自动归 `sample`；打包后端沿用后端默认（`<包名>/*` 归 `result`）。
- 框架自己的文件（`run_manifest.json`、`runner.log`、`state/*`、`patches/*`）由框架声明；补丁快照归 `config`（它是输入的一部分）。

**没有声明者的文件不会被丢弃**：照样列进索引（`role=other`，`producer=null`），并且运行结束时往 stderr 打一行，
点名前几个。这是给插件作者的信号——你的插件写了文件却没声明。

当前注册的全部声明（内置 + 清单型包 + 你装的插件）：

```bash
python3 -m exp_framework.experiment.artifacts
```

## 补丁快照（`patches/`）

`sysctl_nodes` 的每一项、`boot_params` 的每一项、`vendor_hooks` 的每个模块都可以写 `patch`（补丁文件路径）。运行开始时框架把引用到的补丁
**快照**进 `patches/<序号>_<文件名>`，并在 `run_manifest.json` 的 `patches` 数组里记：

| 字段 | 含义 |
|---|---|
| `path` | 配置里写的路径 |
| `resolved` | 实际找到的绝对路径 |
| `snapshot` | 快照在运行目录里的相对路径 |
| `sha256` / `bytes` | 当时内容的哈希和大小——路径以后会挪、会改，哈希不会 |
| `used_by` | 哪些开关引用了它（`sysctl_nodes.kfragd_enabled`、`vendor_hooks.vendor_hook_b` …）；同一个补丁被多个开关引用只存一份 |
| `missing: true` | 找不到文件（此时没有快照，结果里只有路径） |
| `skipped` | 文件超过 8 MB 没有快照（补丁应是文本） |

相对路径依次试：仓库根 → 运行时的当前目录（入队后原配置文件的位置已丢失，所以不能相对配置文件解析）。
`expf validate` 会在入队前就告诉你每个补丁现在能不能找到。**找不到文件不会让实验失败**——补丁追溯是辅助信息，不该因为补丁文件挪了位置就中止一次昂贵的实验——
但会在 manifest 和运行日志里明说，不静默。

**能证明什么，不能证明什么**：能证明“这次运行的配置引用了这个补丁文件，当时的内容哈希是 X”。**不能**证明设备上跑的内核真的包含这个补丁；
那要靠设备身份（内核版本 / 构建指纹，另一项工作）和开关节点本身存在（回读成功）来间接说明。
