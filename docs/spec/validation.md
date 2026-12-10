# 配置校验原则

写配置的人不需要学类型规则。框架按下面三条处理输入。

## 1. 能无歧义转换的值，直接转换

- 写进内核节点的值：数字、布尔、字符串都接受，统一转成文本；布尔写成 `1` / `0`。
- 回读比较时，`1/0/true/false` 与内核布尔参数显示的 `Y/N` 视为同一个值。

实现：`src/exp_framework/utils/values.py`，`sysctl_nodes` 和 `vendor_hooks` 共用。

## 2. 拼错的键名始终报错

键名拼错（`sysctl_node`、`delya`、`pach`）无法自动纠正，按近似名猜测会让实验悄悄按错误配置运行。
入队前报错，并给出"是不是 xxx？"的提示。

## 3. 转换不了的值：有回读的交给回读，没有回读的入队前检查

| 有回读核对（写完读回，不一致就中止） | 没有回读（写错不会被发现） |
|---|---|
| `sysctl_nodes`、`vendor_hooks`、`zram`、`boot_params` | 采样器参数、后端参数、平台参数 |
| 值不必提前校验，回读就是最终检查 | 可选值（enum）、必填项在入队前检查 |

回读结果写进 `run_manifest.json`（`sysctl_nodes`、`vendor_hooks`、`zram` 各自一项），汇总报告里的"实际生效值"取这里。

## 还没按这三条清理的

- `schema.py` 里的 `check` 字段。
- `boot_params.expected` 仍要求字符串。
- `zram`、`exp_ctx` 等键的默认值和可选值，在 `schema.py`、`validation.py` 和运行时代码里各写了一份。
