"""核心配置键的声明表：配置文件里每个键“是什么、怎么写、有哪些子字段、有什么坑”，写在这一处。

采样器 / 后端 / 平台 / 传输这四类插件早就有 `params` 声明（含说明、默认值、枚举），校验、UI 提示、`expf explain` 都读它。
而框架自己的核心键（exp_ctx、sysctl_nodes、zram …）此前只是 validation.py 里的一串名字元组，没有任何说明。
本模块补上这一块，让**同一份声明**同时服务：

  - 校验（`check_config`：sysctl_nodes / boot_params / precondition 的未知键、缺必填、类型错误）；
  - `expf explain <键>`（含义、字段表、注意事项、示例）；
  - UI 的悬停提示和表格里的“说明”列；
  - 对账测试（每个键、每个子字段都必须有 description）。

结构：每个条目是一个 dict，字段含义：
  where        "file"（配置文件顶层）、"config"（config 对象里）或 "sample"（sample_config 里的引擎级键）
  kind         scalar | object | map | list | container
                 scalar    单个值（rounds）
                 object    固定字段的对象（exp_ctx、zram、precondition、backend、transport）
                 map       以名字为键的对象，每个值是 `entry_fields` 描述的对象（vendor_hooks）
                 list      元素是 `item_fields` 描述的对象的数组（sysctl_nodes、boot_params）
                 container 内容由别处声明（platform 由所选平台声明、sample_config 由各采样器声明）
  description  一句话说明（必填）
  fields / item_fields / entry_fields   子字段，词汇同插件 params：type / description / default / enum / required
  note         注意事项（坑）
  example      示例写法
  check        "schema"（本模块校验）或 "custom"（validation.py 里已有专门的校验，这里只提供声明）

不还原是框架的一贯做法：只设置并回读，靠重启复位——相关键的 note 里会写明。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from exp_framework.experiment import manifest as mf
from exp_framework.utils.values import as_text

# ---------------------------------------------------------------------------------------------
# 声明
# ---------------------------------------------------------------------------------------------

_PATCH_DESC = ("引入这个开关的补丁文件路径（相对仓库根或配置文件所在目录均可）。运行时补丁会被快照进运行目录并记录 sha256，"
               "结果和补丁一起带走；不写表示它不对应补丁。")
_DESC_DESC = "这一项是干什么的（给人看，运行时不用）。强烈建议写：几个月后你和 AI 都会靠它想起为什么要设这个值。"

_SPECS: Dict[str, Dict[str, Any]] = {
    # ------------------------------------------------------------ 配置文件顶层
    "config_version": {
        "where": "file", "kind": "scalar", "type": "integer", "required": True, "default": 2,
        "description": "配置格式版本，目前固定为 2。缺它或写成别的值会被拒绝。",
    },
    "name": {
        "where": "file", "kind": "scalar", "type": "string",
        "description": "实验名称：UI 模板列表的标题；运行时写进 run_manifest.json，汇总报告用它作标题。",
    },
    "config": {
        "where": "file", "kind": "container",
        "description": "实验配置本体：在哪个设备、跑什么、设哪些内核开关。下面所有 config.* 键都在这里面。",
    },
    "sample_config": {
        "where": "file", "kind": "container",
        "description": "采样配置。键是采样器名，**键存在即启用**（写 `{}` 就用默认参数），`enabled: false` 显式关闭；"
                       "`mode` 是采样模式（full/light/off，用 `expf sampling` 切换）；`enabled: false` 写在 sample_config 顶层则整轮不采样。"
                       "参数由各采样器自己声明，见 `expf explain <采样器名>`。",
        "note": "数组类参数（如 vmstat 的 keys）写了就是整表替换默认值，不是追加。",
        "example": {"cycle_sample": {"interval_s": 5}, "vmstat": {}},
    },
    "delay": {
        "where": "file", "kind": "scalar", "type": "string",
        "description": "延时启动：秒数，或 `90s` / `40m` / `1.5h`。入队即记下“最早开始时刻”；延时项在队首时会挡住同设备后面的项。",
        "note": "典型用法：内核还在编译时先把新配置排进去。",
    },
    # ------------------------------------------------------------ sample_config 里的引擎级键
    "mode": {
        "where": "sample", "kind": "scalar", "type": "string",
        "enum": ["full", "light", "off"], "default": "full",
        "description": "采样模式。full=按配置启用列出的全部采样器；light=只保留声明为轻量的采样器，并固定保留 vmstat；"
                       "off=整轮不采样。用 `expf sampling <配置> full|light|off` 切换。",
        "note": "老的 sample_config.enabled=false 等价于 off，且优先级更高；expf sampling 会把旧的 enabled 换成 mode。",
        "example": "light",
    },
    "cycle_sample": {
        "where": "sample", "kind": "object", "check": "custom",
        "description": "周期采样引擎的参数段（引擎级，不是可选采样器）：所有周期源（vmstat、buddyinfo、counters …）共用一个设备端采样进程。",
        "fields": {
            "interval_s": {"type": "integer",
                           "description": "各周期源的默认采样间隔（秒）。某个采样器自己写了 interval_s 则以它为准；都不写则取 "
                                          "内置默认模板（default_sample_config.json）里的值。"},
        },
        "example": {"cycle_sample": {"interval_s": 5}},
    },
    # ------------------------------------------------------------ config.*
    "exp_ctx": {
        "where": "config", "kind": "object", "check": "custom",
        "description": "这次实验的身份：叫什么、在哪个平台、哪台设备。",
        "fields": {
            "exp_name": {"type": "string", "description": "实验名。运行目录和队列里的 exp_id 由它加时间戳生成；入队时缺它必须用 --exp-name 补。"},
            "platform": {"type": "string", "required": True,
                         "description": "平台名（pixel / linux / 你写的插件）。同时是队列的分片键，**必填且没有默认值**。"},
            "serial": {"type": "string",
                       "description": "设备标识，可被命令行 --serial 覆盖。adb 是序列号或 ip:端口；ssh 是 user@host（或 ~/.ssh/config 里的别名）；本机传输随便取一个名字。"},
        },
    },
    "backend": {
        "where": "config", "kind": "object", "check": "custom",
        "description": "跑什么负载（测试用例）。`name` 选后端，`config` 是该后端自己的参数。",
        "fields": {
            "name": {"type": "string", "required": True, "description": "后端名；可选项见 `expf explain backend`。"},
            "config": {"type": "object", "description": "该后端自己的参数对象，键由后端声明，见 `expf explain <后端名>`。"},
        },
        "note": "有的内置后端还没有声明 params，写错参数键不会被发现——`expf explain <后端名>` 会标“(未声明)”。",
    },
    "platform": {
        "where": "config", "kind": "container",
        "description": "该平台自己的设置（扁平对象，没有 name/config 包装）。键由平台声明，如 pixel 的 cooldown / lock_freq；"
                       "平台身份写在 exp_ctx.platform，不在这里。",
        "note": "写平台没声明的键会被报为拼错（带“是不是 xxx？”提示）。",
    },
    "transport": {
        "where": "config", "kind": "object", "check": "custom",
        "description": "怎么到达设备那一侧：`{\"name\": \"adb|ssh|local|你自己的\", ...该传输的参数}`。不写就用平台的默认传输。",
        "fields": {
            "name": {"type": "string", "required": True, "description": "传输名；平台支持哪几种见 `expf explain <平台名>`。"},
        },
        "note": "只写和默认不同的参数；ssh 密码绝不进配置，只写 password_file 的路径（权限必须 600）。",
        "example": {"name": "ssh", "port": 2200, "password_file": "~/.expf/pw"},
    },
    "sysctl_nodes": {
        "where": "config", "kind": "list", "check": "schema",
        "description": "要设的内核开关节点（sysctl / sysfs / procfs）。每项一个节点：运行前写入期望值，并**回读核对**，不一致就中止实验。",
        "item_fields": {
            "param": {"type": "string", "required": True, "description": "给人看的名字，日志和回读结果用它标识这一项（如 kfragd_enabled）。"},
            "path": {"type": "string", "required": True, "description": "设备上的节点路径，如 /proc/sys/vm/swappiness。"},
            "expected": {"type": "string", "required": True,
                         "description": "期望值。写数字、布尔、字符串都行（布尔写成 1/0）。形如 `[always]` 的带方括号值表示 sysfs 里“当前选中项”，写入时自动去掉括号，回读按包含匹配。"},
            "description": {"type": "string", "description": _DESC_DESC},
            "patch": {"type": "string", "description": _PATCH_DESC},
        },
        "note": "实验结束**不还原**（框架一贯做法：只设置并回读，靠重启复位）。",
        "example": [{"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60",
                     "description": "回收倾向", "patch": "patches/swappiness.patch"}],
    },
    "boot_params": {
        "where": "config", "kind": "list", "check": "schema",
        "description": "要求设备处于某个启动参数状态。runner 启动时**只读核对**，不匹配就中止（pixel 的 `expf apply --boot-params` 才会去重打包、刷机）。",
        "item_fields": {
            "param": {"type": "string", "required": True, "description": "参数名（如 thp_anon）。"},
            "path": {"type": "string", "description": "读回这个参数的设备节点。新写法省略它：改读 /proc/cmdline 并按 token 精确匹配；显式写了 path 的老条目行为完全不变。"},
            "expected": {"type": "string", "required": True, "description": "期望值。省略 path（新写法）时按 token 精确匹配：含 '=' 的整串本身就是 token（如 cgroup_disable=memory），否则 token 是 \"<param>=<expected>\"（如 thp_anon=16K:never）。"},
            "value": {"type": "string", "description": "[deprecated] 写进 bootconfig 的值，与 expected 不同时用它；只为兼容旧条目保留。新写法把 expected 写成 \"<param>=<v>\" 就够了（如 expected=cgroup_disable=memory → cgroup_disable = memory）。"},
            "contains": {"type": "boolean", "description": "旧写法用：为 true 时按子串匹配。省略 path 的新写法已经是 token 精确匹配，不需要也不受它影响。"},
            "absent": {"type": "boolean", "description": "为 true 时要求“不存在”：匹配结果取反，且重打包时不会把这个 param 写进 bootconfig。用于要求 cmdline 里必须没有某个参数（例如 cgroup_disable=memory 表示 memcg 关，要求它不存在即 memcg 开）。"},
            "description": {"type": "string", "description": _DESC_DESC},
            "patch": {"type": "string", "description": _PATCH_DESC},
        },
        "note": "最简写法只有两项：{\"param\": \"cgroup_disable\", \"expected\": \"cgroup_disable=memory\"}——path 可省、不需要 contains/value。框架在 Linux 主机上不会替你改启动参数，也不会因此重启机器。",
    },
    "precondition": {
        "where": "config", "kind": "object", "check": "schema",
        "description": "每轮实验前的“干净起点”：是否先重启设备、多久做一次。预处理本身（如打碎内存）由后端的 precondition 钩子实现。",
        "fields": {
            "mode": {"type": "string", "enum": ["once", "per_round", "none"],
                     "description": "调度：once = 只第 1 轮做；per_round = 每轮都做；none = 不做。块存在而不写 mode 时默认 once。"},
            "restart": {"type": "boolean", "description": "做的时候是否先重启设备并等它回来。平台必须支持重启，否则校验阶段就会报错。"},
        },
        "note": "重启会让内核开关回到开机状态；vendor_hooks / zram / sysctl_nodes 都在重启**之后**才应用。",
    },
    "rounds": {
        "where": "config", "kind": "scalar", "type": "integer", "default": 1, "check": "custom",
        "description": "框架轮：同一份配置连跑几轮（>= 1 的整数）。1 时运行目录是单层；大于 1 时产物分在 round_N/ 子目录。"
                       "后端自己管理的轮（如 kbuild_ra 的 rounds）是另一层，记在 run_manifest 的 backend_rounds。",
    },
    "zram": {
        "where": "config", "kind": "object", "check": "custom",
        "description": "zram 的完整生命周期（swapoff → reset → 设容量/算法/bypass → mkswap → swapon），"
                       "在 sysctl_nodes 之前一次完成。disksize=0 表示关闭 zram/swap（只做 swapoff+reset，并回读确认）。",
        "fields": {
            "device": {"type": "string", "default": "zram0", "description": "zram 设备名，形如 zramN。"},
            "disksize": {"type": "integer", "required": True, "description": "容量（字节，>= 0），如 8589934592 = 8 GiB；0=关闭 zram/swap。"},
            "comp_algorithm": {"type": "string", "description": "压缩算法，如 lzo-rle / lz4 / zstd；不写则不改。"},
            "multi_pages_bypass": {"type": "integer", "description": "多页压缩绕过开关（0 / 1 或布尔）；这是内核补丁提供的开关，不写则不改。"},
            "compact_threshold": {"type": "integer", "description": "后台 compact 阈值（0-99，0=关闭）；需要支持 zram/compact_threshold 节点的内核补丁，且必须在 disksize 之前写入。"},
            "compact_low_threshold": {"type": "integer", "description": "双水线低水线（0-99，0=关闭低水线过滤）；只有整池碎片率达到该值才排队，必须 <= compact_threshold，且必须在 disksize 之前写入。"},
            "compact_delay_ms": {"type": "integer", "description": "后台 compact 延迟（毫秒，0-60000，0=立即）；需要支持 zram/compact_delay_ms 节点的内核补丁。"},
            "swap_priority": {"type": "integer", "default": 100, "description": "swapon 的优先级。"},
            "reset": {"type": "string", "default": "auto", "enum": ["always", "auto", "never"],
                      "description": "always = 无条件 swapoff+reset 后重设；auto = 目标状态与当前不一致才 reset；never = 绝不 reset，不一致直接失败。"},
        },
        "note": "不还原。",
    },
    "hooks": {
        "where": "config", "kind": "container", "check": "custom",
        "description": "生命周期 hook：键是 <scope>.<action>.<phase> 事件名（支持通配），值是命令列表；"
                       "在 expf 所在的 host 上执行，stdin 收到 JSON payload。",
        "note": "默认非阻塞：超时或非 0 退出只记进 manifest.hook_errors，不影响实验。"
                "事件清单见 docs/spec/hooks.md。",
        "example": {"run.finish.after": [
            {"command": "lark-cli im +messages-send --user-id ou_xxx --text \"$EXPF_EXP_ID $EXPF_HOOK\""}]},
    },
    "vendor_hooks": {
        "where": "config", "kind": "map", "check": "custom",
        "description": "厂商挂钩模块（vendor hook 的内核模块）的加载 / 卸载与参数。以**模块名为键**；在 zram、sysctl_nodes 之前执行。",
        "entry_fields": {
            "state": {"type": "string", "default": "loaded", "enum": ["loaded", "unloaded"],
                      "description": "要求模块处于已加载还是已卸载。内核标 `[permanent]`、被占用或被依赖的模块卸不掉，会在 rmmod 之前就被拒绝并说明原因。"},
            "params": {"type": "object", "description": "模块参数 {参数名: 值}，写到 /sys/module/<模块>/parameters/<参数名> 并回读。state 为 unloaded 时不能写。"},
            "ko": {"type": "string", "description": "设备上 .ko 文件的绝对路径；只在模块当前没加载、要加载它时才用。"},
            "description": {"type": "string", "description": _DESC_DESC},
            "patch": {"type": "string", "description": _PATCH_DESC},
        },
        "note": "不还原。单个钩子点（几百个 android_vh_*）没有开关文件，粒度是“挂钩模块”。详见 docs/spec/vendor_hooks.md。",
        "example": {"vendor_hook_b": {"state": "loaded", "params": {"refill_cpus": "0-3"}, "description": "回收线程绑核"}},
    },
}

# 规范化缓存：fields / item_fields / entry_fields -> 与插件 params 同形的完整规格
_NORM: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
_FIELD_SLOTS = ("fields", "item_fields", "entry_fields")


def _normalize_all() -> None:
    for key, spec in _SPECS.items():
        for slot in _FIELD_SLOTS:
            if slot in spec:
                _NORM[(key, slot)] = mf.normalize_params(spec[slot], f"schema.{key}.{slot}")


_normalize_all()


# ---------------------------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------------------------

def specs() -> Dict[str, Dict[str, Any]]:
    """全部声明（只读使用，不要改）。"""
    return _SPECS


def spec(key: str) -> Optional[Dict[str, Any]]:
    return _SPECS.get(key)


def keys(where: Optional[str] = None) -> Tuple[str, ...]:
    return tuple(k for k, s in _SPECS.items() if where is None or s["where"] == where)


def slot_of(key: str) -> Optional[str]:
    s = _SPECS.get(key) or {}
    return next((slot for slot in _FIELD_SLOTS if slot in s), None)


def field_names(key: str) -> Tuple[str, ...]:
    """某个键的子字段名（按声明顺序）；没有子字段返回空元组。"""
    slot = slot_of(key)
    return tuple(_SPECS[key][slot]) if slot else ()


def fields_of(key: str) -> Dict[str, Dict[str, Any]]:
    """某个键的子字段规格（与插件 params 同形：type / description / default / enum / required）。"""
    slot = slot_of(key)
    return dict(_NORM.get((key, slot), {})) if slot else {}


def lint() -> List[str]:
    """声明自身的体检：每个键、每个子字段都必须有 description。返回问题列表（空 = 通过）。"""
    problems: List[str] = []
    for key, s in _SPECS.items():
        if not (s.get("description") or "").strip():
            problems.append(f"{key}: 缺 description")
        for slot in _FIELD_SLOTS:
            for f, fs in (s.get(slot) or {}).items():
                if not (fs.get("description") or "").strip():
                    problems.append(f"{key}.{f}: 缺 description")
    return problems


# ---------------------------------------------------------------------------------------------
# 校验（check == "schema" 的键）
# ---------------------------------------------------------------------------------------------

def _label(key: str, i: int, el: Any) -> str:
    name = el.get("param") if isinstance(el, dict) else None
    return f"config.{key}[{i}]" + (f"({name})" if isinstance(name, str) and name else "")


def check_key(key: str, value: Any) -> List[str]:
    """按声明校验 config.<key> 的取值，返回错误列表。只处理 check == "schema" 的键，其余返回空。"""
    s = _SPECS.get(key)
    if s is None or s.get("check") != "schema" or value is None:
        return []
    kind = s["kind"]
    if kind == "object":
        if not isinstance(value, dict):
            return [f"config.{key} 必须是对象，得到 {type(value).__name__}"]
        # 写成 null 等于没写（resolve_precondition_mode 一贯如此：`mode: null` 视为未写）
        return mf.check_values(fields_of(key), {k: v for k, v in value.items() if v is not None}, f"config.{key}")
    if kind == "list":
        if not isinstance(value, list):
            return [f"config.{key} 必须是数组（每项一个对象），得到 {type(value).__name__}"]
        errs: List[str] = []
        fields = fields_of(key)
        for i, el in enumerate(value):
            if not isinstance(el, dict):
                errs.append(f"{_label(key, i, el)} 必须是对象，得到 {type(el).__name__}")
                continue
            if key == "sysctl_nodes" and isinstance(el.get("expected"), (bool, int, float)):
                el = {**el, "expected": as_text(el["expected"])}
            errs += mf.check_values(fields, el, _label(key, i, el))
        return errs
    return []


def check_config(conf: Mapping[str, Any]) -> List[str]:
    """校验 config 对象里所有 check == "schema" 的键。"""
    errs: List[str] = []
    for key in keys("config"):
        if key in conf:
            errs += check_key(key, conf[key])
    return errs
