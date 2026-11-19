---
name: exp_framework
description: >
  expf（exp_framework）总入口：声明式、带队列的内核实验框架。一份 JSON 配置声明要设的内核开关、负载和采样，
  框架负责设置并读回开关、排队、运行、收集产物；设备可以是安卓（adb）、Linux 服务器（ssh）或本机。
  做内核 / 系统实验、跑负载并采样 vmstat 等数据时优先用 `expf` 命令。具体动作见 expf-run（跑和看）、
  expf-config（写和改配置）、expf-extend（接入自己的采样器或负载）。
---

# exp_framework 总入口

这个文件只做路由；细节在下面三个 skill 和仓库文档里。

| 你要做的事 | 用哪个 |
|---|---|
| 跑实验、入队、看队列和日志、停掉、只采样 | `expf-run` |
| 写配置、改一两个键、做对照组或参数矩阵、查某个字段什么意思 | `expf-config` |
| 接入自己的采样器 / 测试负载 / 平台 / 传输 | `expf-extend` |

## 硬规则：入队即挂后台等待

`expf enqueue` / `expf matrix --enqueue` 之后必须立刻起后台 shell：

```bash
expf wait <exp_id>... --poll-s 60; echo "WAIT_RC=$?"
```

后台命令退出会唤醒 opencode 的模型；不挂就等于让用户手动来问。细节见 `expf-run` 的"入队后必须挂后台等待"。

## 一句话上手

```bash
expf explain                      # 有哪些配置键、采样器、后端，每项一句话
expf sampling cfg.json light      # 切采样模式：light（轻量）/ off / on（全量）
expf validate examples/01_hello_local/hello.json   # 不接设备、不用 root，先看一份配置会做什么
expf run      examples/01_hello_local/hello.json   # 跑一次完整的只读采样
```

## 去哪看更多

- 项目总览与安装：仓库 `README.md`
- 带输出的小例子，按编号学：`examples/`
- 每个命令的全部选项：`docs/cli.md`
- 一次运行产出的文件：`docs/spec/artifacts.md`
- 本文件瘦身之前的完整内容（Android THP 16KB 场景）：`docs/cases/android_thp_skill_legacy.md`

安装这三个 skill 给本机的 AI 工具：`python3 scripts/install_skills.py --dry-run`，确认后去掉 `--dry-run`。
