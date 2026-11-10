# exp_framework 文档索引

| 文档 | 内容 | 读者 |
|---|---|---|
| [../README.md](../README.md) | 项目总览：解决什么问题、核心设计、安装、第一次跑通、UI | 第一次来的人 |
| [../examples/](../examples/) | 8 个小例子，每个都带配置和 README，按编号从零学到会写自己的采样器；`tests/test_examples.py` 保证配置能通过校验、README 里的命令真实存在 | 所有人 |
| [cases/android_thp_16kb.md](cases/android_thp_16kb.md) | 案例：Android 16KB THP 回退实验的完整复现步骤（框架最早的应用场景） | 想看真实场景的人 |
| [architecture.md](architecture.md) | 框架总体设计：流程、后端接口、设备权限、配置、退出模型 | 开发者 |
| [queue/state-machine.md](queue/state-machine.md) | 队列项状态机：状态、迁移、触发者、终态语义、不变量 | 所有人 |
| [queue/protocol.md](queue/protocol.md) | 队列数据契约：文件布局、字段表、outcome、只读查询 API | 外部消费者（GUI/agent/脚本） |
| [queue/scheduler.md](queue/scheduler.md) | 调度器：spawn/认领、自愈、单实例 | 开发者/运维 |
| [cli.md](cli.md) | `expf` 命令参考：每个子命令的作用、参数、副作用、返回码 | 所有人 |
| [spec/manifest.md](spec/manifest.md) | 采样器/后端包清单规范：目录+清单、字段、参数、source、钩子、发现与错误 | 包作者（含 AI） |
| [spec/artifacts.md](spec/artifacts.md) | 运行目录的产物契约与 `artifacts.json` 索引：布局、字段、角色词汇、`outputs` 声明、写入时机 | 所有人 / 插件作者 |
| [spec/preferences.md](spec/preferences.md) | 共享偏好 `~/.config/expf/preferences.json`：分层与来源、编辑器命令模板、`expf config` | 所有人 |
| [spec/transport.md](spec/transport.md) | 传输层：怎么到达设备侧（adb / ssh / local）、`config.transport`、ssh 认证与密码、契约、写自己的传输、目标系统 | 所有人 / 传输作者 |
| [spec/vendor_hooks.md](spec/vendor_hooks.md) | `config.vendor_hooks`：挂钩模块的加载 / 卸载与参数、为什么独立于 `sysctl_nodes`、卸载前的检查、`[permanent]`、不还原 | 所有人 |
| [spec/hooks.md](spec/hooks.md) | `config.hooks`：生命周期事件名、通配订阅、`when` 过滤、payload/环境变量、失败只记 `hook_errors` | 所有人 / 运维 |
| [spec/plugins.md](spec/plugins.md) | 单文件 Python 插件（平台/后端/采样器）：放哪儿、`params` 声明、信任等级、出错行为 | 插件作者（含 AI） |

## 维护约定

- **单一事实来源**：每个概念只在一篇文档里定义，其他地方链接过去，不复制。
  状态机只在 `queue/state-machine.md`，字段只在 `queue/protocol.md`，
  命令只在 `cli.md`。
- **代码与文档同提交**：改了状态迁移、字段、CLI 子命令/参数，同一个 commit
  更新对应文档；代码 docstring 引用文档路径（如 `docs/queue/protocol.md §3`），
  不重复写规则。
- **契约变更**：`queue/protocol.md` 中的字段与只读 API 只增不删不改名；
  破坏性变更需升级 cursor `version` 并在该文档注明。
- **描述现状，不描述愿景**：文档写当前代码的行为；已知偏差/待办写在对应
  章节的「已知问题」里，修复后删除。
- **测试分两档**：日常用 `pytest -m "not slow"`（约 1.5 分钟）；同步 live 前、合并前跑全量 `pytest`（约 2.5 分钟）。
  `slow` 的清单在 `tests/conftest.py` 的 `SLOW_TESTS`；全量跑完如果末尾出现“跑得慢但没标 slow 的测试”，把它们补进清单。
