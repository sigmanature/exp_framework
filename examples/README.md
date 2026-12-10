# examples：从零到会用，按顺序走

每个目录是一个独立的小例子：一份（或几份）配置 + 一页简短的 README（做什么 / 为什么 / 怎么跑 / 你会看到什么 / 想换成自己的）。
README 里"你会看到"的输出都是**真的跑出来的**，不是想象的。`tests/test_examples.py` 会检查这些：
配置全部能通过 `expf validate`，插件例子能通过 `expf manifest check`，README 里提到的 `expf` 子命令都真实存在——所以它们不会悄悄过期。

| # | 例子 | 学到什么 | 需要 |
|---|---|---|---|
| 01 | [本机 hello](01_hello_local/) | 一次完整的"配置 → 排队 → 运行 → 产物"；`validate` 告诉你要不要 root | 任何 Linux，**无需 root** |
| 02 | [只采样](02_sample_only/) | `expf sample`：同一份配置，剥掉所有会改设备的东西 | 任何 Linux，无需 root |
| 03 | [改键和比较](03_edit_and_diff/) | `expf edit` / `expf diff`：以一份配置为基准出新配置 | 无需设备 |
| 04 | [矩阵](04_matrix/) | `expf matrix`：以几个基础模板为起点批量生成，整批校验 | 无需设备（入队才需要） |
| 05 | [内核开关](05_kernel_switches/) | sysctl 节点 / zram / vendor_hooks 的写法；`description` 与 `patch` | 一台 Linux（root） |
| 06 | [ssh 服务器](06_ssh_linux/) | 传输和平台是分开的；密码怎么处理 | 一台能 ssh 的机器 |
| 07 | [安卓设备](07_android_pixel/) | adb 传输；安卓专用的采样器和后端 | 一台安卓设备 |
| 08 | [自己的采样器](08_sampler_from_a_program/) | 把任何带命令行选项的程序包成采样器 | 任何 Linux，无需 root |

## 查含义，不用翻文档

```bash
expf explain                 # 目录：所有配置键、采样器、后端、平台、传输，每项一句话
expf explain sysctl_nodes    # 某一个的详情：字段、默认值、注意事项、写法
expf explain zram.disksize   # 精确到字段
```

框架的"含义"只写在一处（各插件的 `params` 声明和 `experiment/schema.py`），`expf explain`、`expf validate` 的报错、UI 的悬停提示读的是同一份。

## 想要更多

- 命令的每个选项：[docs/cli.md](../docs/cli.md)
- 写自己的采样器 / 后端 / 平台 / 传输：[docs/spec/](../docs/spec/)
- 设计为什么这样：[docs/architecture.md](../docs/architecture.md)
