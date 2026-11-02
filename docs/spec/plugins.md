# 插件规范：单文件 Python 插件与参数声明

框架里有四种可以扩展的东西，写法**对称**：

| 种类 | config 里怎么用 | 清单型包（目录 + JSON） | 单文件 Python 插件 |
|---|---|---|---|
| 采样器 | `sample_config.<名>` | `samplers/<名>/sampler.json` | `samplers/<名>.py` |
| 后端 | `config.backend.name` + `.config` | `backends/<名>/backend.json` | `backends/<名>.py` |
| 平台 | `config.exp_ctx.platform` + `config.platform` | —（平台需要代码） | `platforms/<名>.py` |
| 传输 | `config.transport` | —（传输需要代码） | `transports/<名>.py`，见 [transport.md](transport.md) |

清单型包的规范见 [manifest.md](manifest.md)（适合“跑一个脚本/读一个内核文件”，不用写 Python）。
本文讲 Python 插件：需要在框架进程里写逻辑（命令式拉起设备、自定义采样循环、复用框架 API）时用。

## 1. 放哪儿

把 `.py` 文件放进任一**插件根**下的对应子目录，下一次任何 `expf` 进程启动就会加载它（runner 每次实验都是新进程，所以不用重启调度器）：

1. 仓库根：`<repo>/samplers/`、`backends/`、`platforms/`、`transports/`
2. 用户目录：`~/.config/expf/samplers/`、`backends/`、`platforms/`、`transports/`
3. 环境变量 `EXPF_PLUGIN_DIRS`（冒号分隔），其下同样分四个子目录

文件名以 `_` 或 `.` 开头的被忽略（放辅助模块用）。不递归子目录。

## 2. 最小例子

平台：

```python
# ~/.config/expf/platforms/myboard.py
from exp_framework.experiment.platform import Platform, register_platform

@register_platform("myboard")
class MyBoard(Platform):
    description = "一句话说明"
    # 可选：`adb devices -l` 的 product 代号（如 oriole）→ 这个平台。
    # UI 用它把设备与平台对上；不声明 = 不参与自动识别（用户自己选平台）。
    device_products = ("myboard", "myboard_pro")
    params = {
        "serial_port": {"type": "string", "required": True, "description": "串口设备，如 /dev/ttyUSB0"},
        "boot_timeout_s": 120,                  # 简写：默认值 120，类型 integer
        "power_cycle": False,
    }

    def prepare_device(self):                   # 每轮 prepare 前；self.cfg 已含声明的默认值
        ...
        return {"serial_port": self.cfg["serial_port"]}      # 并入 run_manifest
```

config 里就是 `"exp_ctx": {"platform": "myboard"}` 加 `"platform": {"serial_port": "/dev/ttyUSB0"}`。

后端（`self.backend_config` 已含声明的默认值）：

```python
# ~/.config/expf/backends/mytest.py
from exp_framework.experiment.experiment import Experiment, register

@register("mytest")
class MyTest(Experiment):
    params = {"duration_s": 30, "mode": {"type": "string", "enum": ["a", "b"], "default": "a"}}
    def prepare(self): return {}
    def run(self): ...
```

采样器（`self.cfg` 是 `sample_config[config_key]`，已按三层默认值合并；**键存在才启用**，和所有采样器一样）：

```python
# ~/.config/expf/samplers/mysamp.py
from exp_framework.experiment.sampler import Sampler, register_sampler

@register_sampler
class MySamp(Sampler):
    name = config_key = "mysamp"
    params = {"interval_s": 5}
    def start(self): ...
    def stop(self): ...
```

基类契约（钩子、顺序、产物目录）见 [../architecture.md](../architecture.md)；现成的内置实现
（`src/exp_framework/backend/`、`platform/`、`experiment/samplers/`）就是最好的范例。

## 3. `params`：与清单同一套词汇

类属性 `params` 与清单里的 `params` **词汇完全相同**（见 [manifest.md §3](manifest.md)）：
`type / default / enum / items / description / required`，支持 `"interval_s": 5` 简写。声明了就得到：

- **校验**：`expf validate` / 入队前报未知键（带“是不是 xxx？”）、类型、枚举、缺必填项；
- **默认值**：用户没写的键，框架在构造时补进 `self.cfg`（平台）/ `self.backend_config`（后端）/ 有效采样配置（采样器）；
- **UI 提示**：参数说明、类型、枚举下拉；`expf validate` 打印“默认: {…}”。

没声明（`params = None`，默认）→ 不校验、原样透传。声明写错（比如 `"type": "float"`）是程序错误，
**加载插件时就失败**，不会拖到某次实验才炸。

## 4. `outputs`：声明你写了哪些文件

插件往运行目录写文件，就在类上声明 `outputs = {匹配模式: 角色}`（词汇与规则见 [artifacts.md](artifacts.md)）。
运行结束时框架据此写 `artifacts.json`；没声明的文件会被列为 `role=other` 并在 stderr 点名，提醒你补上。

```python
class MySamp(Sampler):
    name = config_key = "mysamp"
    outputs = {"mysamp_*.csv": "sample", "mysamp_report.md": "result"}
```

## 5. 信任等级

**加载一个插件 = 在 expf 进程里执行这个文件**，权限就是你自己的账号。runner（每次实验）、调度器守护进程和 GUI 都会加载。
这和清单型包的 `entry` 脚本是同一个信任级别（都是你放进来的代码、都以你的身份跑），区别只是插件跑在框架进程里而不是子进程里：
文件里的死循环、`sys.exit()` 会影响加载它的那个进程。**不要把不信任的文件放进插件目录。**

## 6. 出错时（不静默）

| 情况 | 行为 |
|---|---|
| 文件抛异常 / 语法错 / `sys.exit` / 声明写错 | 整个文件**不生效**（回滚它注册的一切，不留一半），其它文件不受影响 |
| 与内置、清单型包或别的插件**重名** | 整个文件被拒绝，**不覆盖**已有的 |
| 一个文件没注册任何东西 / 放错目录（`platforms/` 下注册了后端） | 拒绝，并说明该怎么改 |

每次失败都会：① 进程启动时往 stderr 打一行（哪个文件、什么原因）；② config 里用了未注册的名字时，报错信息附上这些失败原因；
③ `expf manifest check` 逐个列出。

## 7. 检查

```bash
expf manifest check                         # 检查全部标准目录：清单型包 + Python 插件，逐项 OK/FAIL
expf manifest check ./myboard.py            # 检查某个文件（种类由它注册的东西决定）
expf manifest check --kind platform         # 只看某一种
```

输出形如：

```
OK    platform myboard            python  myboard.py             params: boot_timeout_s, power_cycle, serial_port
FAIL  python   /home/me/.config/expf/backends/broken.py
      ManifestError: backend 'broken': params.x: type 必须是 [...]，得到 'float'（broken.py:3）
```

## 8. 采样器的两种架构与目标语义

采样器按“谁解析”分两种，按“目标进程怎么解析”再分三种。两条轴独立，不要混着说。

### 8.1 谁解析

**A. 二进制只采样，Python 解析**（tasktime、simpleperf）

```text
start()    拉起二进制，stdout 落到工作目录
stop()     只停进程、收文件，不解析
finalize() 读原始输出，算 delta / 直方图 / 汇总，写 result
```

适合：需要首末差分、跨 interval 求和、多段输出合并、直方图解析的工具。
声明 `outputs` 时把原始文件标 `sample`、解析结果标 `result`。

**B. 二进制采样并解析，框架只搬运**（vmstat、counters、buddyinfo 等清单包）

```text
start()    跑 entry，或部署 source
stop()     停进程 / 停设备端循环，收文件
finalize() 没有
```

适合：工具自己的输出就是最终数据，或者只需要 kv/rows 这种机械格式转换。
需要语义解析时，回到 A 写 Python 采样器；不要在 manifest 里塞解析 DSL。

判断标准只有一句：**输出还需要“算”才能用吗？** 要算就是 A，不用算就是 B。

### 8.2 目标进程语义

| 语义 | 行为 | 当前例子 |
|---|---|---|
| `resolve-once` | start 时解析一次；目标退出/重启后不再跟踪 | tasktime 的 `procs` |
| `wait-appear` | 轮询 pidfile 或名字，最多 `wait_s`，只等第一次出现 | simpleperf 的 `target_pid_file` / `wait_s` |
| `follow-restart` | 目标每次重启都重新 attach | 框架允许，当前没有采样器实现 |

共享解析在 `exp_framework/utils/device_targets.py`（`TargetSpec` / `resolve_targets`）。
这个模块只提供前两种；`follow-restart` **不由框架统一提供，但框架也不禁止**：采样器可以在
`start()` 里自己轮询 pid、重新 attach，并在 `stop()`/`finalize()` 里合并多段数据。
是否可行取决于两件事：工具能不能动态 attach，以及多段输出怎么合并。

写文档或 `params.description` 时，必须带上解析语义，例如：

```text
procs: 按进程名跟踪（pgrep -x，start 时解析一次；不会跟随重启）
```

只说“支持进程名”不够：读者会以为 App 重启后还能继续采。
