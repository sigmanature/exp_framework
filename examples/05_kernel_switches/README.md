# 05 · 内核开关的完整写法：sysctl 节点、zram、vendor_hooks

**做什么**：一次实验要设很多内核开关时，每一项写清楚 **是什么、为什么、对应哪个补丁**。这份配置同时用到三种"改内核状态"的块。
**为什么**：内核实验的特点是"补丁改动少、变量多"——开关一多，人和 AI 都容易（1）忘了开必要的前置开关，（2）忘了关某个开关，结果作废。
说明和补丁写在配置里，几个月后还能知道每一项为什么在那儿。

> 需要 root（写内核节点、加载内核模块）和一台可 ssh 的 Linux 机器（把 `user@host` 换成你的）。`expf validate` 会列出全部"需要 root"的理由。

```bash
expf validate examples/05_kernel_switches/switches.json
expf check    examples/05_kernel_switches/switches.json --serial user@host   # 只读：对比设备现状，不改任何东西
expf apply    examples/05_kernel_switches/switches.json --serial user@host   # 写入并回读，然后什么都不跑
```

## 三种块各管什么，执行顺序

运行时依次是：`vendor_hooks` → `zram` → `sysctl_nodes`（再采样）。

| 块 | 做什么 | 回读核对 |
|---|---|---|
| `vendor_hooks` | 加载 / 卸载厂商挂钩模块，写模块参数（以**模块名**为键，不是列表） | 读 `/proc/modules` 确认状态真的变了，再读回参数 |
| `zram` | zram 的完整生命周期（swapoff → reset → 容量 / 算法 → mkswap → swapon） | 读回容量、算法、是否 swap 在用 |
| `sysctl_nodes` | 往节点写值（`/proc/sys/...`、`/sys/...`） | 读回，和 `expected` 比对，不一致就中止实验 |

## 每个字段

- `description`：这一项是干什么的（给人看，运行时不用）。**强烈建议写**。
- `patch`：引入这个开关的补丁文件。运行时补丁被**快照**进运行目录的 `patches/` 并记 sha256，结果和补丁一起带走；`expf validate` 会提前告诉你路径能不能找到。
- `expected: "[never]"`：带方括号 = sysfs 里"当前选中项"的写法，写入时自动去掉括号，回读按包含匹配。
- `vendor_hooks.<模块>.state`：`loaded` / `unloaded`。内核标 `[permanent]` 的模块**卸不掉**，`expf check` 会在你动手前就告诉你。

## 不还原

实验结束**不会**把这些开关改回去（框架一贯的做法：只设置并回读，靠重启复位）。想要干净的起点，用 `precondition: {"restart": true}`——
重启发生在应用这些开关**之前**，所以开关不会被重启冲掉。

字段含义随时可查：`expf explain sysctl_nodes`、`expf explain zram`、`expf explain vendor_hooks`。
