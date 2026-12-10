# 实验数据汇总（草案，未实现）

## 用户体验

1. 实验跑完，运行目录里自动多一份 `summary.tsv`：这次 run 每轮的关键数值，一行一个。
2. 想看一批实验的对比：`expf report <运行目录...> --group-by zram.comp_algorithm`，得到一个报告目录：
   - `report.docx`：标题（配置里的 `name`）、配置差异表、数据表、结论段（留空给人或 AI 写）。可以直接导入飞书。
   - `tables.md`：和报告里相同的表，纯 Markdown，方便核对和 diff。
   - `audit.md`：哪些 run 缺了哪些指标、每组几次 run 几轮、波动多大、哪些 run 的汇总失败了。
3. AI 查历史数据：`expf list --all --json` 找 run，`expf metrics <运行目录>` 看这个 run 有哪些指标、各是什么意思，
   `expf report` 出表。不需要 grep `.worklog`。
4. `expf explain <后端或采样器>` 列出它产出的指标及说明。

## 后端 / 采样器要提供的东西

**指标说明**：写在 `backend.json` / `sampler.json`（Python 插件写在类属性）里，每个指标只写说明和单位，可选写补丁路径：

```json
"metrics": {
  "pageout_s": {"description": "对 100MB 调用 MADV_PAGEOUT 的耗时", "unit": "s"},
  "pageoutrun": {"description": "kswapd 执行 pageout 的次数（每轮增量）", "unit": "次", "patch": "patches/xxx.patch"}
}
```

**汇总钩子 `summarize`**：和 `prepare` / `cleanup` 一样，在清单里写一个脚本路径（Python 插件写一个方法）。
它只读运行目录，输出一张固定格式的表。和其他钩子的区别：

- 只在主机上运行，不碰设备；输入只有运行目录（环境变量 `EXPF_RUN_DIR`），输出写到 `EXPF_SUMMARY`。
- 实验结束后自动运行一次；之后可以用 `expf summarize <运行目录...>` 对历史 run 重跑。
- 失败不影响实验结果，只记进 `run_manifest.json` 的 `summary_errors`，`audit.md` 里列出。

**输出格式**（TSV，带表头，一行一个数值）：

| 列 | 含义 |
|---|---|
| `metric` | 指标名，必须在 `metrics` 里有说明 |
| `value` | 数值；计数器写本轮增量，不写累计值 |
| `round` | 第几轮（后端自己的轮次也写在这里） |
| `subject` | 可选：这个数属于谁，比如应用包名、分组名 |
| `source` | 来源文件和行号，如 `madvise_pagout/16k_multipage.tsv:3` |

框架把各个钩子的输出合并成运行目录下的 `summary.tsv`（多一列 `producer`）。

## 框架负责的部分

- 实验条件：取 `run_manifest.json` 里的回读结果（`sysctl_nodes`、`zram`、`vendor_hooks`）和配置差异，生成配置差异表。
- 数据表：按 `--group-by` 分组，每组每个指标给出 run 数、轮数、均值、CV（变异系数，标准差除以均值）、相对第一组的差值和百分比。
- 审计：缺失指标、汇总失败、每组只有 1 次 run 时注明"波动只反映同一次开机内的重复"。
- docx：Markdown 写好后用 pandoc 转换；没装 pandoc 时只出 md。

## 第一版不做

- trace、smaps 这类大文件的聚合。
- 跨后端统一指标名。
- 自动写结论。结论段由人或 AI 按 `experiment-report-writer` 的写法补。

## 待确认

- `summarize` 输出用 TSV 还是 JSON Lines。TSV 更适合 shell 脚本直接写。
- 报告目录默认放在哪：第一个运行目录旁边，还是 `~/.worklog/reports/<时间>_<name>/`。
