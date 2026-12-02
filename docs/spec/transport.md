# 传输层：框架怎么到达“设备那一侧”

**传输（transport）** 回答一个问题：框架要在被测设备上执行命令、传文件的时候，*通过什么连上它*。
它和平台、案例是三件独立的事：

| 概念 | 回答的问题 | 例子 |
|---|---|---|
| 案例（后端/采样器的 `runs_on`） | 进程在哪一侧跑 | `host` = 跑 expf 的这台机器；`device` = 被测设备那一侧 |
| 平台 | 设备是什么、怎么准备、默认用哪种传输 | `pixel`、`cvd`、`linux`（内置）、你自己写的 |
| **传输** | **怎么到达设备那一侧** | `adb`、`ssh`、`local` |
| 设备标识（`--serial`） | 在该传输里的地址 | adb 序列号或 `ip:端口`、`user@host`、任意名字 |

所以“设备那一侧”由传输决定：`adb` 是那台手机，`ssh` 是远端服务器，`local` 就是这台机器本身。

## 1. 三种内置传输

| 名字 | 说明（UI 卡片下那行小字） | 设备标识 | 设备侧暂存目录 | 特权 |
|---|---|---|---|---|
| `adb` | 适用于主机控制安卓设备测试（USB 或无线 adb） | adb 序列号，或无线的 `ip:端口` | `/data/local/tmp` | adbd 已是 root → 直接；`adb root` 成功 → 直接；否则 `su -c` |
| `ssh` | 适用于主机用 SSH 控制服务器/虚拟机测试 | `user@host`（或 `~/.ssh/config` 里的别名） | `/tmp` | uid 0 → 直接；`sudo -n`；还不行且配了 `password_file` → `sudo -S`（密码经 ssh 标准输入） |
| `local` | 在运行 expf 的这台机器上直接测试 | 任意名字（如 `local`） | `/tmp` | uid 0 → 直接；否则 `sudo -n` |

无线 adb 不是新传输：它还是 `adb`，设备标识变成 `ip:端口`（cvd 就是这样，设备标识 `127.0.0.1:16533`）。

### UI 的设备下拉

`expf ui` 顶部的“设备”是可编辑下拉，候选来自两处（只读，不改队列）：

- **绿点 / 在线**：当前 `adb devices -l` 探测到的设备（打开窗口、点 ⟳、展开下拉时自动探测；遵守 `adb_bin` 设置）；
  tooltip 会显示 `model · product`（如 `Pixel_6 · oriole`、`PRIVATE_MODEL · unknown_board`）。
- **灰圈 / 历史**：`~/.worklog/run_cursor.json` 与 `run_cursor_history.json` 里用过的设备标识。

平台识别看 `product`（设备代号），不看序列号或 model：每个平台用 `device_products` 声明自己的 product，
`pixel` 声明 `oriole/raven/…`，`cvd` 声明 `cvd/aosp_cf_x86_64_phone/…`，`private_device` 声明 `private_device`。
在线设备按 `adb devices -l` 的 product 查表；离线设备用历史里的平台。**不在任何平台声明里的 product（例如小米 `unknown_board`）
就是 unknown**：列表里保留、不自动切平台、入队也不拦，由用户自己负责。

同一个 product 被多个平台声明时，按继承关系收敛：**插件变体**（用 `class Variant(Base)` 继承基础平台，
因而继承了它的 `device_products`，如 `pixel_boot_image` 之于 `pixel`、`private_device_image` 之于 `private_device`）
不改变设备身份，推断结果给基础平台；变体平台只有配置里显式写 `exp_ctx.platform` 才会用，且不会被当成冲突。
互不继承的平台（不是同一类设备）抢同一 product 时不猜，仍返回 unknown。

CLI 和 UI 共用这份推断：`expf devices` 直接列出在线设备与推断结果；`status/peek/log/wait-free` 不给
`--platform` 时先按 product 推断、再退回队列历史；`enqueue/check/apply/sample/run` 会先按 `--serial` 推断，
配置里没写平台就补上，写了但与设备冲突就拒绝（避免把 Pixel 的节点写到别的机器）。

切换平台时，确定属于别的平台的设备会被换掉/清空；点选设备或手输回车时，能判断平台就跟着切，判不了只提示。
SSH 没有设备枚举，灰圈只表示历史用过，连通性请点「测试连接」。

历史按每次 run 的 `config_path` 读 `config.transport.name` 归类，所以 linux 平台下 ssh 主机和 `local` 不会混在一起；
读不到 spec 时才退回“平台支持哪些传输”的判断。换传输会记住各传输上次使用的设备（adb 序列号不会带进 `user@host` 输入框），
仍然可以直接手打任意设备标识。历史文件坏了只在状态栏提示，不阻断界面。

## 2. 怎么选

平台声明自己支持哪些传输，**第一个是默认**（`Platform.transports`）。配置里不写就用默认，所以现有模板一个字都不用改：

```json
"config": {
  "exp_ctx": {"platform": "host1", "serial": "test@203.0.113.10"},
  "transport": {"name": "ssh", "password_file": "~/.config/expf/secrets/host1_pw"},
  ...
}
```

写法是“名字加参数”，和后端 `{"name", "config"}` 同一种思路，传输自己的参数写在同一层。参数由传输自己声明（`params`，
与清单/平台/后端同一套词汇），拼错、类型不对、平台不支持这个传输，`expf validate` 和入队前都会报错：

```
config.transport.name: 平台 'pixel' 不支持传输 'ssh'；支持: ['adb']
config.transport(ssh): 未知参数 'prot'（是不是 'port'？）；已声明: [...]
```

`expf validate` 会打印实际会用的传输、来源（`config.transport` 还是“平台 X 默认”）、没写由声明补上的默认值、设备侧暂存目录，
以及平台的目标系统。

### ssh 的设置

| 参数 | 默认 | 含义 |
|---|---|---|
| `port` | 22 | SSH 端口 |
| `identity_file` | — | 私钥文件；不写则用 ssh 默认（ssh-agent / `~/.ssh/config` / 默认私钥） |
| `password_file` | — | 密码文件路径（**权限必须 600**）。不写 = 只用密钥登录 |
| `connect_timeout_s` | 10 | 建立连接超时 |
| `control_persist_s` | 300 | 连接复用：主连接空闲多久后退出 |
| `ssh_bin` / `scp_bin` | `ssh` / `scp` | 高级：可执行文件 |

**连接复用**：采样器每秒都要执行命令，每次新建 SSH 连接（握手 + 认证）约 500 ms；框架用 OpenSSH 的 ControlMaster，第一条命令
建主连接，之后每条约 17 ms（对真实服务器实测）。主连接的控制套接字放在 `~/.cache/expf/ssh/`（目录权限 700）。

**主机密钥**：`StrictHostKeyChecking=accept-new`——第一次见到的主机记进 `~/.ssh/known_hosts`，之后指纹变了就拒绝连接。不会关闭校验。

### 密码是怎么处理的

只有配了 `password_file` 才会用密码，且**密码永远不出现在**命令行、环境变量的值、配置、`run_manifest.json`、日志里：

- 配置里只有文件**路径**（`run_manifest.json` 会记录完整配置，配置还会被复制、分享，所以密码本身绝不能进配置）。
- 认证走 OpenSSH 的 `SSH_ASKPASS` 机制（8.4+ 的 `SSH_ASKPASS_REQUIRE=force`）：框架生成一个只含 `cat "$EXPF_SSH_PASSWORD_FILE"` 的小脚本
  （`~/.cache/expf/ssh/askpass.sh`，权限 700），ssh 需要密码时调用它。环境变量里放的是密码**文件的路径**。
- 密码只在建立主连接时用一次。
- `sudo` 需要密码时（`sudo -n` 不行），同一个密码经 **ssh 的标准输入**交给 `sudo -S -p ''`，不进远端命令行（远端 `ps` 看不到）。
- 文件权限比 600 宽（组/其他人可读）、文件不存在、不是普通文件：`ensure_available` 直接报错并给出 `chmod 600 …`。
- 不写 `password_file` 时用 `BatchMode=yes`：绝不弹密码提示，认证失败立刻报错而不是卡住等输入。

创建密码文件：`install -m 600 /dev/null ~/.config/expf/secrets/host1_pw && printf '%s\n' '<密码>' > ~/.config/expf/secrets/host1_pw`。
**密码只是临时方案**：能用密钥就用密钥（`ssh-copy-id`），然后去掉 `password_file`。

## 3. 契约（写自己的传输要实现什么）

必须实现 5 个原语，其余由基类用 `run()` 组合出来（`shell`、`shell_root`、`shell_cp`、`shell_retry`）：

| 原语 | 语义 |
|---|---|
| `run(serial, cmd, *, root, tty, timeout_s, stop_event)` | 在设备侧执行**一条交给 POSIX sh 的命令字符串**，返回 `CompletedProcess`。返回码非 0 **不抛**；超时或 `stop_event` 置位抛 `subprocess.TimeoutExpired`（并杀掉整个进程树，不留孙进程攥着输出管道） |
| `push(serial, local, remote)` / `pull(serial, remote, local)` | 语义同 `adb push/pull`：目录拷进已存在的目标目录时落在 `目标/末段名`；失败不抛，返回非 0 + stderr |
| `is_online(serial)` | 设备现在能不能用 |
| `ensure_privilege(serial)` | 探测并记住特权模式（`run(root=True)` 之前必须调用）；没有可用方式抛 `RuntimeError` |
| `ensure_privilege_if_possible(serial)`（可选，有默认实现） | 尽量拿特权；拿不到而 `privilege_optional = True` 时记成无特权模式并返回原因，否则照抛。local / ssh 是 True，adb 是 False |

可选：`ensure_available()`（本机需要的工具在不在）、`devices()`（能枚举的设备）、`scratch_dir`（设备侧暂存目录，默认 `/tmp`）。

所有传输都必须满足的行为（`tests/test_transport_contract.py` 对三种内置传输跑同一批用例）：命令的标准输入一律是 `/dev/null`
（否则 `adb shell`/`ssh` 会吃掉调用者终端上的键盘输入）、超时/中断要杀整个进程树、特权命令在探测前调用是**报错**而不是悄悄降级。

### 特权按需（local / ssh）

以前 runner 一启动就探测特权，没有 root 也没有免密 sudo 就直接退出，哪怕这次只是只读采样——没有真机、想在自己的 Linux 机器上先试一下的人，
第一条命令就失败。现在：

- **`local` / `ssh` 拿不到特权时不再一律退出**：先看这份配置**真的需要 root 吗**（`expf validate` 会打印 `需要 root: 是/否`，并列出全部理由）。
  不需要（只读采样）就醒目地打一行"没有 root / 免密 sudo，以普通用户运行"，以普通用户继续；需要就在**改任何东西之前**停下，
  写明理由、为什么拿不到、怎么办。
- **`adb` 一行没变**：Android 上要读的很多节点本来就要 root，而且 `adb root` 会重启 adbd，时机必须稳定。
- "需要 root"的判定（有一条成立就需要，**全部理由都会列出**）：
  - 配置里有会改设备状态的块：`sysctl_nodes` / `zram` / `vendor_hooks` / `precondition.restart`；
  - 平台声明需要：`linux` 平台默认每轮固定 CPU 调频（`cpu_governor` / `no_turbo`），所以默认需要——想零特权试一下，把这两项置为空串；
  - 启用的采样器 / 后端声明了 `requires_root`。**没声明的一律按"需要"**；只有确认普通用户就能读的才标 `false`：
    `vmstat`、`buddyinfo`、`counters`、`cpufreq`、`thermal`，以及不碰设备的后端 `idle`、`prepare_only`。
    `pagetypeinfo` 在有的内核上只有 root 能读（本机实测），所以保持"需要"。
- 这是**声明**，不是对设备的探测：声明说"通常不需要"，设备上仍可能读不到。读不到时采样器照常把失败逐条记下来，不会静默。
- 写自己的插件时：在 `sampler.json` / `backend.json` 里写 `"requires_root": false`，或在 Python 类上写 `requires_root = False`。
- 无特权模式下 `run(root=True)` 按当前用户执行（不加 `sudo`）。

## 4. 写一个自己的传输

丢一个文件到 `~/.config/expf/transports/`（或仓库根、`$EXPF_PLUGIN_DIRS` 下的 `transports/`），下一次任何 `expf` 进程启动就加载：

```python
# ~/.config/expf/transports/docker.py
import subprocess
from exp_framework.transport import Transport, register_transport

@register_transport("docker")
class DockerExec(Transport):
    description = "测试在 Docker 容器里跑;设备标识是容器名"          # 就是 UI 卡片下那行小字
    scratch_dir = "/tmp"
    params = {"docker_bin": "docker"}                              # 简写：默认值 "docker"

    def run(self, serial, cmd, *, root=False, tty=False, timeout_s=30, stop_event=None):
        user = ["-u", "0"] if root else []
        return subprocess.run([self.cfg["docker_bin"], "exec", *user, serial, "sh", "-c", cmd],
                              capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL)
    def push(self, serial, local, remote, *, timeout_s=60, stop_event=None): ...   # docker cp
    def pull(self, serial, remote, local, *, timeout_s=60, stop_event=None): ...
    def is_online(self, serial): ...
    def ensure_privilege(self, serial): ...
```

平台再把它列进自己的 `transports`，用户就能 `config.transport: {"name": "docker"}`。加载失败不静默（stderr、校验报错里都带原因）、
与内置或别的插件重名报错且不覆盖、`expf manifest check --kind transport` 逐个列出——规则同其它 Python 插件，见 [plugins.md](plugins.md)。
**信任等级**：传输会看到并执行 expf 发给设备的每一条命令，只放你自己写或看过的文件。

## 5. 目标系统：采样器/后端需要什么

“logcat 需要 Android”是**目标系统**的属性，不是传输的属性（经 docker 或跳板机连 Android 设备也行）。所以：

- 平台声明 `target_os`（`android`、`linux`…），默认 `android`（所有现有平台都是）；
- 采样器/后端声明 `requires_os = ("android",)`；Python 插件写在类上（simpleperf、power、tasktime、logcat、memstress、douyin_swipe、frag_ab），
  清单型包写在 `sampler.json` / `backend.json` 里（如打包后端 `madvise_pagout` 的 `requires_os: ["android"]`）；
- 不匹配在校验阶段就报错：`采样器 'simpleperf' 需要目标系统 ['android']，平台 'host1' 的目标系统是 'linux'`。
  没声明 `requires_os` 的（vmstat、buddyinfo、counters、pagetypeinfo、thermal、cpufreq、drop_caches、lock_stat、trace、idle…）在任何目标上都放行。

## 6. 通用代码怎么用传输

通用代码（runner、sysctl 节点读写、采样引擎、exec_proc、后端）只用 `exp_framework.transport` 的顶层函数，按设备标识找到绑定的传输：
`transport.shell(serial, cmd)`、`shell_root`、`shell_cp`、`run`、`push`、`pull`、`is_online`、`scratch_dir(serial)`。
入口（runner、`expf check|apply|sample`）调用 `transport.setup(config, serial)` 绑定；**没绑定就直接报错**，不会悄悄退回 adb。
设备侧的临时目录一律问 `transport.scratch_dir(serial)`，不要写死 `/data/local/tmp`。

只属于 Android 的动作（logcat 流、`adb install`、fastboot 刷机、`adb reboot`）不抽象，显式用 adb（`exp_framework.transport.adb`）。

`sysctl_nodes` 的设置与回读只是“经传输执行 `echo v > 节点` / `cat 节点`”，不认识具体系统。

## 7. expf UI 里的“测试目标”

配置区上方有一行“测试目标”：三张矢量图标卡片（**ADB**：手机加安卓小机器人；**SSH**：终端；**本机**：显示器），每张卡片下的小字就是传输自己的
`description`；用户插件注册的传输自动多出一张卡（插头图标）。卡片、选项、测试都是从传输的声明里生成的，UI 里没有按名字写死的分支。

- **选中某张卡**：设备栏的形态随之变化——adb 是“序列号或无线 ip:端口”并带 ⟳ 刷新按钮（只有 adb 有 `devices`）；ssh 是 `user@host`；本机固定为
  `local` 且不可编辑。离开“本机”时不会把 `local` 带进别的传输的输入框。
- **平台与传输互相约束**：没明确选过传输时，传输跟着平台的默认走（换平台，卡片跟着换）；一旦用户明确点了某张卡（或在“连接选项”里设置了值），
  平台下拉就只列支持该传输的平台，当前平台不支持时自动换成第一个并在状态栏说明。没有任何平台支持该传输时，卡片上标“暂无平台支持”，
  平台保持不变，提交时由校验给出明确原因。
- **config.transport 怎么写**：传输是平台的默认且没有任何设置 → 不写（模板保持干净）；否则写成 `{"name": ..., ...只含非默认值的参数}`。
  载入模板时 `config.transport` 从配置树里取走交给“测试目标”区域，提交与“另存为模板”时再写回——配置树里不会有一份会打架的拷贝。
- **连接选项…**：按传输的 `params` 声明生成表单（整数→数字框，布尔→勾选框，其余→文本框；密码文件一栏的提示明说“填路径，不是密码本身”），只返回与默认不同的值；点确定时用
  和 `expf validate` 同一份校验，不合法不关窗。
- **测试连接**：调用传输的 `check_connection(serial)`，在后台线程里跑，结果显示在按钮右边（绿✓/红✗，含原因与耗时），迟到的旧结果不会覆盖新的。
  它是只读的：adb 不会执行 `adb root`（那会重启设备上的 adbd），所以只确认设备在线并注明“未探测 root”；ssh 会登录一次并探测特权；
  本机报告系统与特权模式。**密码永远不会出现在界面或日志里**，只有 `password_file` 的路径。
- 第一次升级后窗口布局会重置一次（工具栏多了“测试目标”一行，旧布局会把它挤没）。

## 8. 内置的 `linux` 平台

ssh 和本机传输需要一个声明了它们的平台，框架内置了最小的一个：`exp_ctx.platform: "linux"`（`platform/linux.py`）。
它很小：不拉起机器，只做你配置的事，外加每轮固定 CPU 调频状态（见下表 `config.platform`）：

| | 行为 |
|---|---|
| 传输 | `ssh`（默认）、`local`；`adb` 会被校验拒绝 |
| 目标系统 | `linux`：安卓专用的采样器（simpleperf / power / tasktime）和后端（memstress / douyin_swipe / frag_ab，以及声明了 `requires_os` 的打包后端如 madvise_pagout）在校验阶段就被拒绝，并说明原因 |
| 通用采样器与后端 | vmstat / buddyinfo / counters / thermal / pagetypeinfo / cpufreq / drop_caches / lock_stat / trace …；`idle` / `prepare_only`，以及你自己的后端插件（如编译内核） |
| `config.sysctl_nodes` | 照常写入并回读 |
| `config.boot_params` | **只读检查**，不匹配就中止实验；框架不会改启动参数 |
| `config.precondition.restart` | **支持**：平台声明了 `supports_restart`，用 `grub-reboot`（`reboot_entry` 非空时）+ `systemctl reboot` 重启并等回来。非安卓且没声明 `supports_restart` 的平台写了会在校验阶段报错 |
| `config.platform` | `reboot_entry`（一次性 GRUB 条目）、`reboot_settle_s`（重启回来后等几秒）、`cpu_governor`（默认 `performance`）、`no_turbo`（默认 `1`）；后两项每轮写入并回读记录，置空串 = 不碰 CPU。写别的键会被报为拼错 |
| `config.vendor_hooks` | 可用，见 [vendor_hooks.md](vendor_hooks.md) |
| 设备标识 | ssh：`user@host`（或 `~/.ssh/config` 里的别名）；local：任意名字（UI 里固定为 `local`） |

起手模板：`config/linux_host_sample.json`（空等 60 秒，每 5 秒采 vmstat 和 buddyinfo，不改任何状态）。在 UI 里选这个模板，
“测试目标”选 SSH 填 `user@host`（或选本机），入队即可。命令行：

```bash
expf validate config/linux_host_sample.json
expf sample config/linux_host_sample.json --serial user@host --duration 120
```

需要比它多做点事（比如进入某个 cgroup、挂载某个文件系统），就复制它的写法写一个自己的平台插件
（`~/.config/expf/platforms/xxx.py` 或 `EXPF_PLUGIN_DIRS`），覆盖 `prepare_device` / `teardown` 等钩子即可。

## 9. 已知边界

- ssh / 本机要配合声明了它们的平台才能用：内置的 `linux` 平台（见 §8）就是。如果你把它摘掉或还没有平台声明某个传输，
  那张卡片会标“暂无平台支持”。
- cvd 平台自己的 `adb_bin` 设置只用于它的生命周期命令；通用命令走 `config.transport` 里 adb 传输的 `adb_bin`（默认 PATH 里的 `adb`）。
- `tools/` 下的独立脚本是 Android 专用的，入口处用 `transport.use(serial, privilege=True)` 绑定 adb。
