# 03 · 以一份配置为基准出新配置：`expf edit` 和 `expf diff`

**做什么**：不用手改 JSON、也不用复制整份文件——指定要改的键，立刻得到一份只变更这些键的新配置；再用 `diff` 看两份差在哪。
**为什么**：实验变体往往和基线只差两三个值。复制整份文件会让"到底哪里不同"消失在几十行里（仓库里 123 份模板和最相似的另一份只差 3 个值以内）。

```bash
cd examples/03_edit_and_diff

# 1. 默认只预览：看会改什么，不写任何文件。直接写 路径=值，不用区分改和加
expf edit base.json backend.duration_s=60 'sysctl_nodes[param=swappiness].expected=100' vmstat.extra_keys=thp_fault_alloc

# 2. 满意了，另存一份（-o；已存在则拒绝，除非 --force）
expf edit base.json backend.duration_s=60 -o longer.json

# 3. 比较两份
expf diff base.json longer.json
```

## 你会看到（第 1 条）

```
~ config.backend.config.duration_s: 30 → 60
~ config.sysctl_nodes[param=swappiness].expected: "60" → "100"
+ sample_config.vmstat.extra_keys = ["thp_fault_alloc"]
config.sysctl_nodes[param=swappiness].expected: 声明是字符串，已把 100 当作 "100"
sample_config.vmstat.extra_keys: 它是数组，值是单个元素，已追加一项（要整体替换请写成 [...]）
校验通过。未写出（预览）：加 -o 输出文件 或 -i 原地修改
```

注意几件事：

- **有值就改，没有就新增**：`duration_s` 原来有，所以是改；`vmstat.extra_keys` 原来没有，所以是新增。不用区分 `--set` 和 `--append`。
- **数组上：单个元素是追加，写成 `[...]` 才是整体替换**。所以 `vmstat.extra_keys=thp_fault_alloc` 得到的是 `["thp_fault_alloc"]`，
  并会告诉你它被当成了追加。`[a,b]` 里的字符串要加引号（`'["a","b"]'`），不加会被拒绝而不是猜。
- **列表里的元素按名字选，不按下标**：`sysctl_nodes[param=swappiness]`。下标会随增删变化，名字不会。带方括号的路径要加引号。
- **路径可以省略**：前缀可省（`vmstat.extra_keys` = `sample_config.vmstat.extra_keys`），`backend` 的参数也不用写 `.config`
  （`backend.duration_s` = `backend.config.duration_s`）。输出里始终是完整路径，和写进文件的结构一致。
- **类型按字段声明处理**：`expected` 声明是字符串，你写 `100` 它按 `"100"` 处理并告诉你，不用记引号。
- **改完必须通过校验才写出**：`sysctl_nodes` 里写错的键（`expcted`）会被拒绝并提示"是不是 'expected'？"，不会留半成品。
- 想**明确意图**时，`--set`（替换）、`--append`（追加）、`--unset`（删除）仍然可用；删除必须明确写 `--unset`。
- 想在**默认基础上多采几个 vmstat 键**，用 `extra_keys`（追加）；写 `keys` 是整表替换默认的 343 项——`edit` 会在这种情况下警告你。

每个键是什么意思：`expf explain sysctl_nodes`、`expf explain vmstat.extra_keys`。
