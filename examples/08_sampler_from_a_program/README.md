# 08 · 把一个外部程序包成采样器

**做什么**：框架自带的采样器不够用时，**不用改框架**——写一个程序，再配一份很小的清单，它就成了一个采样器：配置里写一行启用，
框架负责启动它、给它配置好的参数、用 `SIGINT` 停止它、把它写的文件收进实验产物。
**为什么**：这条路让任何"自带命令行选项的工具"都能直接接入：把它的选项声明成 `params`，
`runs_on` 写在哪里跑，就够了。本例用一个任何 Linux 都有的东西（读 `/proc/vmstat` 的 swap 计数）演示整套机制。

## 文件

```
samplers/swapwatch/
├── swapwatch        ← 程序本身（文件名与目录同名、不带后缀 = 自动成为入口）
└── sampler.json     ← 清单：描述、在哪跑、需不需要 root、参数
config.json          ← 用它的配置
```

`sampler.json` 里每个字段：

| 字段 | 意思 |
|---|---|
| `description` | 一句话（`expf explain swapwatch` 和 UI 提示读它） |
| `runs_on` | `host` = 在运行 expf 的这台机器上跑；`device` = 推到设备上跑 |
| `requires_root` | 需要 root 吗；**没写 = 需要**。确认普通用户就能跑的写 `false`，没有 root 的机器上才能用 |
| `params` | 参数声明：配置里写的值会按声明校验，并**自动变成命令行选项**（`interval_s: 2` → `--interval_s 2`） |

## 跑

```bash
export EXPF_PLUGIN_DIRS=$PWD/examples/08_sampler_from_a_program       # 告诉框架去哪找插件（也可放到 ~/.config/expf/samplers/）
expf manifest check examples/08_sampler_from_a_program/samplers/swapwatch   # 检查这个包
expf explain swapwatch                                                      # 框架已经认识它了
expf run examples/08_sampler_from_a_program/config.json
```

## 你会看到

```
[local] swapwatch: 启动 host:swapwatch --interval_s 2
[local] swapwatch: 已停止 signal=INT exited=True exit_code=0; 产物 4 个文件 → .../swapwatch
...
[...] 终态 done  reason=ok  ok
```

产物目录里 `swapwatch/swap.txt` 是它写的：

```
1793518436 pswpin 259050089 pswpout 328091849
1793518438 pswpin 259050104 pswpout 328091849
```

## 写自己的程序要遵守的约定

- **参数**：按 `params` 里的声明变成命令行选项（标量 → `--名 值`；布尔 true → 只带选项；数组 → 逗号拼成一个值）。
- **输出**：往环境变量 `$EXPF_OUT` 指向的目录里写；**这个目录里所有文件**在结束时被收进实验产物。
- **停止**：框架先发 `SIGINT`，宽限后升级 `SIGTERM`、再 `SIGKILL`。程序收到 `SIGINT` 要**把缓冲落盘并正常退出**（很多工具按 Ctrl-C 打印汇总并退出，正好是这个约定）。
- 启动后立刻退出会被当作启动失败（框架等约 1 秒确认它还活着），原因写进错误。

完整规范：`docs/spec/manifest.md`；写一个 Python 类而不是脚本的方式：`docs/spec/plugins.md`。
