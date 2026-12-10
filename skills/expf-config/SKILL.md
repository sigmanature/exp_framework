---
name: expf-config
description: >
  写、改、批量生成 expf 实验配置，或者不确定配置里某个键是什么意思、能填什么值时使用。
  优先用 `expf explain` 查含义（不用翻文档或猜），用 `expf edit` / `expf diff` 以一份已有配置为基准只改几个键，
  用 `expf matrix` 把几个基础模板和几组取值交叉成一批配置并逐份校验。比手改 JSON、复制整份文件更不容易出错。
  触发场景：写新配置、给配置加 sysctl 节点 / zram / vendor_hooks / 采样器、做对照组或参数扫描、比较两份配置、
  解释某个字段、改完检查配置是否合法。
---

# 写和改 expf 配置

配置写好之后怎么跑，见 `expf-run`。

## 先查含义

```bash
expf explain                  # 目录：所有配置键、采样器、后端、平台、传输，每项一句话
expf explain sysctl_nodes     # 某一项的详情：字段、默认值、注意事项
expf explain zram.disksize    # 精确到一个字段
expf explain <名字> --json    # 给脚本用
```

`explain` 读的是各插件自己声明的参数，`validate` 的报错读的是同一份，所以以它为准。有现成的写法可以抄：仓库 `examples/` 和配置集群 `$XDG_CONFIG_HOME/expf/configs/`。

## 配置放哪

`expf configs path` 打印默认集群（`$XDG_CONFIG_HOME/expf/configs`）；`expf configs list` 列出配置。
`expf run baseline_4k` 不带路径时在集群里找（NAME 或 NAME.json）；显式路径优先。
额外根：`EXPF_CONFIG_DIRS=/a:/b`（左→右，先于默认目录）。仓库不保存个人配置。

## 改一个键：以已有配置为基准

```bash
expf edit base.json backend.duration_s=60                     # 直接写 路径=值；默认只预览，不写文件
expf edit base.json backend.duration_s=60 'sysctl_nodes[param=swappiness].expected=100' -o new.json   # -o 另存；-i 原地改
expf edit base.json vmstat.extra_keys=thp_fault_alloc --unset backend.duration_s -o new.json
expf diff base.json new.json                                  # 看两份差在哪
```

- **有值就改，没有就新增**。数组上写单个元素是追加一项，写成 `[...]`（字符串要加引号）才是整体替换。删除必须写 `--unset`。
- 列表里的元素**按名字选**（`sysctl_nodes[param=swappiness]`），不要用下标；带方括号的路径要加引号。
- 前缀可省（`zram.disksize`），`backend` 的参数也不用写 `.config`。输出里始终是完整路径。
- 改完必须通过校验才写出。想明确意图时仍可用 `--set`（替换）、`--append`（追加）。
- **数组默认整表替换**。想在默认采样键后面多加几个，用 `vmstat.extra_keys` / `counters.extra_keys` 追加，不要写 `keys`。

## 一批配置：矩阵

```bash
expf matrix --base mode_a.json mode_b.json --axis zram.comp_algorithm=lzo-rle,lz4,zstd --out ~/runs/sweep
```

- 每个"模式"写成一份基础模板（一个模式要同时改好几个值时就这样）；`--axis 键=值1,值2` 是要交叉的取值。
- 不加 `--out` 只预览表格。任何一格不合法，整批都不会写出。`--out` 不能放在 `/tmp` 下。
- 写出的 `matrix_manifest.json` 记录每一格的来源和差异；`expf matrix --from <它>` 原样复现。
- 加 `--enqueue --serial X` 才会入队；入队前先看一遍预览。

## 检查

`expf validate <配置>`：离线检查，并写明"需要 root: 是/否"和原因。

## 切采样模式

`expf sampling cfg.json light|off|on`：只改 `sample_config.mode`（light = vmstat + 轻量采样器，on = 全量，off = 不采样），采样器参数不丢；已入队 / 在跑的实验用入队时的快照，不受影响。详见 `docs/spec/sampling.md`。

## 要点

- `sysctl_nodes` 的每项需要 `param`、`path`、`expected`，可选 `description`（这个开关是干什么的）和 `patch`（对应的补丁文件路径，运行时会随结果一起存档）。
- `vendor_hooks` 先于 `zram` 执行，`zram` 先于 `sysctl_nodes`。
- 框架只设置并读回，不会还原；要不要关某个开关，在下一份配置里写。
