# vendor_hooks：挂钩模块的状态与参数

`config.vendor_hooks` 管的是内核里的**挂钩模块**——厂商用来挂 vendor hook（内核在关键路径上留给厂商的回调点）的可加载内核模块，
例如 `vendor_hook_b`、`vendor_hook_e`。让一次实验里“某个厂商模块是否加载、它的开关参数是多少”成为配置的一部分，
和 `sysctl_nodes`、`zram` 一样可以写进模板、校验、入队、回读核对。

## 为什么不是 `sysctl_nodes`

| | `sysctl_nodes` | `vendor_hooks` |
|---|---|---|
| 做什么 | 往一个节点写一个值 | 加载 / 卸载一个模块（`insmod` / `rmmod`），再写它的参数 |
| 执行顺序 | 靠后 | **最先**：模块加载之后才会出现 `/sys/module/<模块>/parameters/*`，后面的 zram / sysctl_nodes 可能要用 |
| 怎么验证 | 读回节点值 | 读 `/proc/modules` 看模块在不在，再读回参数值 |
| 风险 | 低 | 卸载可能让系统异常——所以配置里是显式写出来的，并且**卸载前先检查** |

和 `zram` 一样，同一个东西只能有一个所有者：模块已经写在 `vendor_hooks` 里，就不能再在 `sysctl_nodes` 里写它的
`/sys/module/<模块>/parameters/…` 节点（校验会报冲突并告诉你该改成什么）。没写 `vendor_hooks` 的老模板照旧用 `sysctl_nodes` 写，不受影响。

## 怎么写

以**模块名为键**的对象（不是列表：界面里没有 `[0] [1]` 这种下标，也不可能写出重复的模块）：

```json
"vendor_hooks": {
  "vendor_hook_b": {
    "state": "loaded",
    "params": {"refill_cpus": "0-3"},
    "ko": "/vendor_dlkm/lib/modules/vendor_hook_b.ko",
    "description": "回收线程绑核",
    "patch": "patches/vendor_hook_b_refill.patch"
  },
  "vendor_hook_c": {"state": "unloaded", "description": "实验期间关掉 DAMON"}
}
```

| 字段 | 含义 | 什么时候不用写 |
|---|---|---|
| 键（模块名） | `/proc/modules` 里的名字。只能含字母、数字、下划线（内核把 `-` 当 `_`） | 必写 |
| `state` | `loaded`（要求已加载）或 `unloaded`（要求已卸载） | 默认 `loaded` |
| `params` | `{参数名: 值}`，写到 `/sys/module/<模块>/parameters/<参数名>`。值可以是字符串 / 整数 / 布尔（布尔写成 1/0，内核读回 Y/N 也算一致） | 不改参数就不写；`state: unloaded` 时不能写 |
| `ko` | **设备上** `.ko` 文件的绝对路径。只在模块当前没加载、要加载它时才用 | 模块本来就加载着，或只想卸载 |
| `description` | 这一项是干什么的（给人看，运行时不用） | 随意，但建议写 |
| `patch` | 引入这个模块 / 参数的补丁路径。**目前只记录路径**（会进 `run_manifest.json` 的 `config`），随结果一起带走；自动打包补丁还没做 | 没有补丁就不写 |

## 运行时做什么

每个模块按配置顺序：

1. 读 `/proc/modules`。
2. 调状态：要卸载就 `rmmod <模块>`；要加载且没加载就 `insmod <ko> [参数=值 …]`。**命令返回 0 不算数**，
   做完重新读 `/proc/modules` 确认状态真的变了。
3. 写参数并**回读**，回读值和期望不一致就是失败（内核可能钳制或忽略了你的值）。

任何一项失败，实验在采样前就终止（`vendor_hooks verify failed: […]`），每条失败原因都带着具体信息。
一个模块失败不影响其它模块继续做完，这样一次能看到全部问题。

**不还原。** 和框架里其它设置一致：只设置并回读，靠重启复位。卸载更是如此——设备上的 `.ko` 不一定还在。
`precondition.restart` 重启会让模块回到开机状态，`vendor_hooks` 在重启**之后**才应用。

## 卸载什么时候会被提前拒绝

`/proc/modules` 里内核自己会标出不能卸的模块，框架在 `rmmod` **之前**就检查，并说清楚原因：

| 情况 | `/proc/modules` 里的样子 | 提示 |
|---|---|---|
| 没有退出函数 | 依赖列表字段里有 `[permanent]` | 卸不掉：`[permanent]`：模块没有退出函数，内核不允许卸载 |
| 被占用 | 引用计数 > 0 | 引用计数 N，正在被使用 |
| 被别的模块依赖 | 依赖列表里有模块名 | 被其它模块依赖 […] |

小米 private_device 上实测：`mem_hooks`、`vendor_hook_a` 是 `[permanent]`；`vendor_hook_b`、`vendor_hook_c`、`vendor_hook_d`、
`vendor_hook_e` 等没有标记，**理论上**能卸（没有实际试过卸载）。

## 命令里怎么用

| 命令 | 对 `vendor_hooks` 做什么 |
|---|---|
| `expf validate` | 校验形状；打印 `vendor_hooks: {vendor_hook_b=loaded+1参数, …}`。不连设备 |
| `expf check` | **只读**。逐项对比当前状态与参数；对 `state: unloaded` 的模块**提前**告诉你“卸不掉”以及原因；对 `loaded` 但没加载又没写 `ko` 的模块提前警告。永不 `insmod` / `rmmod` / 写参数 |
| `expf apply` | 按上面的流程执行，然后什么都不跑；排在 `zram`、`sysctl_nodes` 之前 |
| `expf sample` | **剥离** `vendor_hooks`（采样模式承诺不改设备状态） |
| `expf run` / `enqueue` | runner 每轮在 `precondition` 之后、`zram` 之前应用 |

## 不支持的

- **单个钩子点**：内核里有几百个 `android_vh_*` / `android_rvh_*` 钩子点，它们自己没有开关文件，也没法从用户态验证某个钩子是否生效。
  所以这里的粒度是“挂钩模块”和它的参数，不是单个钩子点。你自己的补丁给某个钩子加了开关节点，用 `params` 或 `sysctl_nodes` 写它即可。
- **`insmod` 命令行里含空白的参数值**：命令行表达不了。先不带它加载，再对已加载的模块用 `params` 写入。
- 补丁的自动打包。
