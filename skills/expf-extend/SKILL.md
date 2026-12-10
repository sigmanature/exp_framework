---
name: expf-extend
description: >
  框架自带的采样器 / 测试负载 / 平台 / 传输不够用、想接入自己的东西时使用：比如把一个现成的命令行工具
  （perf、自己写的脚本）包成 expf 采样器，或者加一种新的负载、新的设备平台、新的连接方式。
  优先用 expf 的插件机制，而不是在每次实验里手写启动和收集脚本：只要暴露一套参数声明，框架就会校验它、在 `expf explain` 里列出它、
  把配置里的值交给它、把它产生的文件收进实验产物。
  触发场景：想采一个框架没有的数据、想加一个测试用例、想让 expf 支持一种新设备或新的连接方式、写 sampler.json / 插件、`expf manifest check`。
---

# 给 expf 加自己的组件

## 先选哪条路

| 你想做的 | 用什么 |
|---|---|
| 把**一个现成程序**（命令行工具、脚本）包成采样器或负载 | **清单包**：一个程序 + 一份 `sampler.json`（负载是 `backend.json`），不用写 Python |
| 需要在框架进程里做逻辑、或要加新的**平台 / 传输** | **单文件 Python 插件** |

大多数时候清单包就够了。可运行的完整例子：仓库 `examples/08_sampler_from_a_program/`。

## 清单包：程序 + 清单

```
samplers/mytool/
├── mytool            ← 入口：文件名等于目录名、不带后缀
└── sampler.json      ← description、runs_on(host|device)、requires_root、params
```

- `params` 里声明的参数，配置里写的值会按声明校验，并**自动变成命令行选项**（`interval_s: 2` → `--interval_s 2`）。
- 程序往环境变量 `$EXPF_OUT` 指向的目录写文件，结束时目录里所有文件被收进产物。
- 停止时先发 `SIGINT`，宽限后升级 `SIGTERM`、`SIGKILL`；程序收到 `SIGINT` 要落盘并正常退出（很多工具按 Ctrl-C 打印汇总，正好是这个约定）。
- `requires_root` **不写 = 需要**。确认普通用户能跑的写 `false`。每个参数都写 `description`，`expf explain` 和 UI 读它。

## 放哪、怎么启用、怎么检查

```bash
# 放到下面任一位置（清单包在 samplers/ 或 backends/ 下；Python 插件另有 platforms/ transports/）
#   ~/.config/expf/samplers/          或      $EXPF_PLUGIN_DIRS/samplers/   （冒号分隔多个目录）
expf manifest check [路径]     # 检查：清单合法、入口可执行、每个参数有说明
expf explain mytool            # 框架已经认识它了
```

然后在配置的 `sample_config` 里加一个同名的键，就启用了。

## 单文件 Python 插件

放 `~/.config/expf/{samplers,backends,platforms,transports}/` 下，继承对应基类并注册。**加载一个插件 = 在 expf 进程里执行这个文件**，
不要放不信任的文件。出错时整个文件不生效，原因在 stderr 和 `expf manifest check` 里。

## 查规范，不要凭印象写

- 清单包：仓库 `docs/spec/manifest.md`
- Python 插件：`docs/spec/plugins.md`；传输：`docs/spec/transport.md`
- 现有实现可以当模板：`samplers/` 下的清单包，`src/exp_framework/experiment/samplers/` 下的内置采样器。
