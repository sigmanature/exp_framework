"""配置形状校验：纯函数，不碰设备、不碰队列、不占任何资源。

同一个函数用在两个时机（出错语义都是"快速返回"，因为都还没申请资源）：
  1. 入队时（`expf enqueue` / GUI 入队前 / `expf validate`）：用户立刻看到错误，不入队。
  2. runner 认领队列项之前（experiment.runner._plan）：队列项可能排了很久，
     期间插件/代码可能变了，认领前再校验一次；不通过则拒绝该项（config_invalid）。

只做"形状"层面的校验（字段存在/类型/注册名/枚举值/未知键）。依赖设备状态的检查
（sysctl 回读、vmstat key 是否存在、进程名能否解析……）仍留在持锁阶段或
`expf check`，因为它们只有设备处于准备好的状态时才有意义。

旧写法不留兼容：遇到旧字段直接报错并给出迁移提示（scripts/migrate_sample_config.py）。
"""
from __future__ import annotations

import difflib
from typing import Any, Dict, List, Optional, Sequence

from exp_framework.experiment import pyplugins
from exp_framework.experiment.config import (SAMPLE_MODES, backend_from_config,
                                             resolve_precondition_mode,
                                             resolve_rounds,
                                             sampler_config_keys)

_MIGRATE_HINT = "（用 scripts/migrate_sample_config.py 迁移旧配置）"
_MIGRATE_HINT_CLEAN = "\n清理/迁移模板里的遗留键与字段位置: python3 scripts/clean_templates.py <路径> --write"
CONFIG_VERSION = 2


class ConfigError(ValueError):
    """配置不合法。入队时返回 2 不入队；runner 认领前抛出则拒绝该队列项。"""


# 顶层合法键。其它一律报错——以前不管顶层未知键，于是 116 个模板里混进了 `_template`、
# 从不被读取的 `serial`、以及 39 份 run_manifest 复制来的空占位键（start_host_ts/status/...），
# 谁也没发现。拼写错误（比如 `delya`）同样会被悄悄忽略，实验按没有延时去跑。
from exp_framework.experiment import schema  # 核心键的声明表：键名、子字段、说明都读它，这里不再各写一份

TOP_LEVEL_KEYS = schema.keys("file")
_RUNTIME_KEYS = ("start_host_ts", "end_host_ts", "status", "packages_resolved", "samples", "sample_errors")


# config 层与 exp_ctx 层的合法键。同样的道理：未知键以前被静默忽略（拼错 `sysctl_node` 实验照跑、什么都没设）。
CONFIG_KEYS = schema.keys("config")
EXP_CTX_KEYS = schema.field_names("exp_ctx")
ZRAM_KEYS = schema.field_names("zram")
_DEAD_CONFIG_KEYS = {
    "counters": "没有任何代码读 config.counters（采样的 counters 在 sample_config.counters）",
    "interval_s": "没有任何代码读 config.interval_s（采样间隔在 sample_config.cycle_sample.interval_s 与各采样器的 interval_s）",
}
_PLATFORM_OWNED_CTX = ("vendor_boot_dir", "vendor_boot_dist_dir")


def _unknown_key_errors(obj: Dict[str, Any], allowed: Sequence[str], where: str,
                        special: Optional[Dict[str, str]] = None) -> List[str]:
    import difflib
    errs = []
    for k in obj:
        if k in allowed:
            continue
        if special and k in special:
            errs.append(f"{where}.{k}: {special[k]}")
            continue
        hint = difflib.get_close_matches(str(k), list(allowed), n=1)
        errs.append(f"{where}: 未知键 {k!r}" + (f"（是不是 {hint[0]!r}？）" if hint else "")
                    + f"；允许: {list(allowed)}")
    return errs


def _vendor_hook_errors(hooks: Any, nodes: Sequence[Dict[str, Any]]) -> List[str]:
    """config.vendor_hooks 形状校验：以模块名为键的对象；并禁止和 sysctl_nodes 里同一模块的参数节点混用
    （和 zram 一样：同一个东西只能有一个所有者，免得两处都能改、谁先谁后说不清）。"""
    from exp_framework.utils import vendor_hook as vh
    if hooks is None:
        return []
    if not isinstance(hooks, dict):
        return [f"config.vendor_hooks 必须是以模块名为键的对象（如 {{\"vendor_hook_b\": {{...}}}}），得到 {type(hooks).__name__}"]
    errs: List[str] = []
    for mod, item in hooks.items():
        where = f"config.vendor_hooks.{mod}"
        if not isinstance(mod, str) or not vh.NAME_RE.match(mod):
            errs.append(f"config.vendor_hooks 的模块名 {mod!r} 不合法：只能含字母、数字、下划线"
                        f"（内核把 `-` 当 `_`，/proc/modules 里显示的是下划线）")
            continue
        if not isinstance(item, dict):
            errs.append(f"{where} 必须是对象，得到 {type(item).__name__}")
            continue
        errs += _unknown_key_errors(item, schema.field_names("vendor_hooks"), where)
        state = item.get("state", "loaded")
        if state not in vh.STATES:
            errs.append(f"{where}.state 必须是 {' / '.join(vh.STATES)}，得到 {state!r}")
        params = item.get("params")
        if params is not None:
            if not isinstance(params, dict):
                errs.append(f"{where}.params 必须是 {{参数名: 值}} 对象，得到 {type(params).__name__}")
            else:
                if state == "unloaded" and params:
                    errs.append(f"{where}：state=unloaded 时没有参数可写，请删掉 params（或把 state 改成 loaded）")
                for p, v in params.items():
                    if not isinstance(p, str) or not vh.NAME_RE.match(p):
                        errs.append(f"{where}.params 的参数名 {p!r} 不合法：只能含字母、数字、下划线")
                    if isinstance(v, bool) or isinstance(v, (int, str)):
                        if isinstance(v, str) and ("\n" in v or "\r" in v):
                            errs.append(f"{where}.params.{p} 的值不能含换行")
                    else:
                        errs.append(f"{where}.params.{p} 必须是字符串 / 整数 / 布尔，得到 {type(v).__name__}")
        ko = item.get("ko")
        if ko is not None and (not isinstance(ko, str) or not ko.startswith("/")):
            errs.append(f"{where}.ko 必须是设备上 .ko 文件的绝对路径（以 / 开头），得到 {ko!r}")
        for key in ("description", "patch"):
            if key in item and not isinstance(item[key], str):
                errs.append(f"{where}.{key} 必须是字符串，得到 {type(item[key]).__name__}")
    owned = [m for m in hooks if isinstance(m, str)]
    for n in nodes or []:
        path = str((n or {}).get("path", ""))
        for m in owned:
            if path.startswith(f"/sys/module/{m}/parameters/"):
                errs.append(f"config.vendor_hooks 与 sysctl_nodes 冲突：模块 {m} 由 config.vendor_hooks 管理，"
                            f"请把 sysctl_nodes 里的 {path} 改成 vendor_hooks.{m}.params."
                            f"{path.rsplit('/', 1)[-1]}")
    return errs




def _hooks_errors(hooks: Any) -> List[str]:
    """config.hooks 形状校验：事件名必须能匹配到生命周期点，条目字段固定。"""
    if hooks is None:
        return []
    if not isinstance(hooks, dict):
        return [f"config.hooks 必须是对象，得到 {hooks!r}"]
    from exp_framework.experiment.hooks import HOOK_EVENTS
    import fnmatch
    errs: List[str] = []
    allowed = {"command", "timeout_s", "when"}
    for pattern, entries in hooks.items():
        if not isinstance(pattern, str) or not pattern.strip():
            errs.append(f"config.hooks 的键必须是非空字符串，得到 {pattern!r}")
            continue
        if not any(fnmatch.fnmatchcase(e, pattern) for e in HOOK_EVENTS):
            errs.append(
                f"config.hooks 的键 {pattern!r} 匹配不到任何生命周期点；"
                f"可用：{sorted(HOOK_EVENTS)}")
            continue
        if not isinstance(entries, list) or not entries:
            errs.append(f"config.hooks[{pattern!r}] 必须是非空列表")
            continue
        for i, entry in enumerate(entries):
            where = f"config.hooks[{pattern!r}][{i}]"
            if not isinstance(entry, dict):
                errs.append(f"{where} 必须是对象")
                continue
            unknown = set(entry) - allowed
            if unknown:
                errs.append(f"{where} 有未知字段 {sorted(unknown)}；允许：{sorted(allowed)}")
            if not str(entry.get("command") or "").strip():
                errs.append(f"{where}.command 必须是非空字符串")
            ts = entry.get("timeout_s")
            if ts is not None and (not isinstance(ts, (int, float)) or ts <= 0):
                errs.append(f"{where}.timeout_s 必须是正数")
            if "when" in entry and not isinstance(entry["when"], dict):
                errs.append(f"{where}.when 必须是对象")
    return errs

def _zram_errors(zram: Any, nodes: Sequence[Dict[str, Any]]) -> List[str]:
    """config.zram 形状校验，并禁止和旧 sysctl_nodes 里的 zram 节点混用。"""
    if zram is None:
        return []
    if not isinstance(zram, dict):
        return [f"config.zram 必须是对象，得到 {zram!r}"]
    errs = _unknown_key_errors(zram, ZRAM_KEYS, "config.zram")
    dev = zram.get("device", "zram0")
    if not isinstance(dev, str) or not dev.startswith("zram") or \
            not dev[4:].isdigit():
        errs.append(f"config.zram.device 必须是 zramN，得到 {dev!r}")
    try:
        _zsize = int(str(zram.get("disksize")))
        if _zsize < 0:
            raise ValueError
    except (TypeError, ValueError):
        errs.append("config.zram.disksize 必须是 >= 0 的整数（0=关闭 zram/swap）")
        _zsize = None
    alg = zram.get("comp_algorithm")
    if alg is not None and (not isinstance(alg, str) or not alg.strip()):
        errs.append("config.zram.comp_algorithm 必须是非空字符串")
    if _zsize == 0 and (alg is not None or "multi_pages_bypass" in zram):
        errs.append("config.zram.disksize=0 时不能再设置 comp_algorithm / multi_pages_bypass")
    if "multi_pages_bypass" in zram:
        byp = zram["multi_pages_bypass"]
        if not (isinstance(byp, bool) or
                (isinstance(byp, int) and byp in (0, 1))):
            errs.append(
                "config.zram.multi_pages_bypass 必须是 0/1 或 boolean")
    prio = zram.get("swap_priority", 100)
    if not isinstance(prio, int):
        errs.append("config.zram.swap_priority 必须是整数")
    reset = zram.get("reset", "auto")
    if reset not in ("always", "auto", "never"):
        errs.append(
            f"config.zram.reset 必须是 always/auto/never，得到 {reset!r}")
    bad_nodes = [str(n.get("path")) for n in nodes or []
                 if "zram" in str(n.get("path", ""))]
    if bad_nodes:
        errs.append(
            "config.zram 与 sysctl_nodes 里的 zram 节点冲突："
            f"zram 统一由 config.zram 管理，请从 sysctl_nodes 删除 {bad_nodes}")
    return errs


def _check_top_level_keys(cfg: Dict[str, Any]) -> None:
    import difflib
    errs = []
    for k in cfg:
        if k in TOP_LEVEL_KEYS:
            continue
        if k == "_template":
            errs.append("`_template` 已改名为 `name`")
        elif k == "serial":
            errs.append("顶层 `serial` 不起作用（设备由 --serial 或 config.exp_ctx.serial 指定），请删除")
        elif k in _RUNTIME_KEYS:
            errs.append(f"`{k}` 是运行结果字段（run_manifest 里才有），不属于输入配置，请删除")
        else:
            hint = difflib.get_close_matches(str(k), list(TOP_LEVEL_KEYS), n=1)
            errs.append(f"未知顶层键 {k!r}" + (f"（是不是 {hint[0]!r}？）" if hint else ""))
    if errs:
        raise ConfigError("顶层键不合法:\n  - " + "\n  - ".join(errs)
                          + f"\n允许的顶层键: {list(TOP_LEVEL_KEYS)}。清理模板可运行 "
                            f"`python3 scripts/clean_templates.py <路径> --write`")


def validate_config(cfg: Dict[str, Any]) -> None:
    """校验输入 config（含 config / sample_config 顶层结构）；不合法抛 ConfigError。"""
    if not isinstance(cfg, dict) or not isinstance(cfg.get("config"), dict):
        raise ConfigError("配置缺少 config 对象")
    if cfg.get("config_version") != CONFIG_VERSION:
        # 新旧格式里同一份 JSON 含义可能相反（如 power:{} 旧=缺省也开，新=不写才关），
        # 不能靠结构猜，所以要求显式版本标记；旧配置必须迁移后才能用。
        raise ConfigError(
            f"配置缺少 config_version: {CONFIG_VERSION}（当前为旧格式或未标注版本）"
            + _MIGRATE_HINT)
    _check_top_level_keys(cfg)
    conf = cfg["config"]
    shape_errs = _unknown_key_errors(conf, CONFIG_KEYS, "config", special=_DEAD_CONFIG_KEYS)
    shape_errs += _zram_errors(conf.get("zram"), conf.get("sysctl_nodes") or [])
    shape_errs += _hooks_errors(conf.get("hooks"))
    shape_errs += _vendor_hook_errors(conf.get("vendor_hooks"), conf.get("sysctl_nodes") or [])
    shape_errs += schema.check_config(conf)       # sysctl_nodes / boot_params / precondition：未知键、缺必填、类型

    # 注册表由 import 副作用填充；放在函数内以避免 CLI 无谓地提前加载后端模块。
    import exp_framework.backend  # noqa: F401
    import exp_framework.platform  # noqa: F401
    from exp_framework.experiment.experiment import REGISTRY
    from exp_framework.experiment.platform import PLATFORM_REGISTRY

    # case 轴：backend.name 必须存在且已注册
    backend = conf.get("backend")
    name = backend.get("name") if isinstance(backend, dict) else None
    if not name:
        raise ConfigError("最终配置缺少 config.backend.name（检查 backend 是否被勾选）")
    if name not in REGISTRY:
        from exp_framework.backend import packaged as pkg_backend
        broken = {_pkg_name(path): msg for path, msg in pkg_backend.DISCOVERY_ERRORS.items()}
        if name in broken:
            raise ConfigError(f"后端 {name!r} 的包加载失败: {broken[name]}")
        raise ConfigError(f"后端 {name!r} 未注册。已注册: {sorted(REGISTRY)}"
                          + pyplugins.load_errors_note("backend"))
    # 参数严格校验：打包后端按清单，Python 后端（含插件）按类上的 params 声明；都没声明 = 不校验
    from exp_framework.experiment import manifest as mf
    m = getattr(REGISTRY[name], "manifest", None)
    decl = _declared(REGISTRY[name])
    if m is not None or decl is not None:
        bcfg = backend.get("config") or {}
        if not isinstance(bcfg, dict):
            raise ConfigError(f"config.backend.config 应为对象，得到 {bcfg!r}")
        where = f"config.backend.config({name})"
        errs = (mf.validate_values(m, bcfg, where) if m is not None
                else mf.check_values(decl, bcfg, where))
        if errs:
            raise ConfigError("后端参数不合法:\n  - " + "\n  - ".join(errs))

    # platform 轴：身份只有一个来源 config.exp_ctx.platform
    ctx = conf.get("exp_ctx")
    if not isinstance(ctx, dict):
        raise ConfigError("config.exp_ctx 缺失或不是对象（平台身份 exp_ctx.platform 写在这里）")
    if "domain" in ctx:
        raise ConfigError("config.exp_ctx.domain 已移除，请改用 exp_ctx.platform"
                          + _MIGRATE_HINT)
    shape_errs += _unknown_key_errors(
        ctx, EXP_CTX_KEYS, "config.exp_ctx",
        special={k: f"是平台自己的设置，已迁到 config.platform.{k}（exp_ctx 只放 exp_name/platform/serial）"
                 for k in _PLATFORM_OWNED_CTX})
    pname = ctx.get("platform")
    if not pname:
        raise ConfigError("config.exp_ctx.platform 缺失（平台身份的唯一来源，同时是队列分片键）")
    if pname not in PLATFORM_REGISTRY:
        raise ConfigError(f"平台 {pname!r} 未注册。已注册: {sorted(PLATFORM_REGISTRY)}"
                          + pyplugins.load_errors_note("platform"))
    plat = conf.get("platform")
    if plat is not None:
        if not isinstance(plat, dict):
            raise ConfigError("config.platform 必须是对象（该平台自己的设置，如 cooldown/lock_freq）")
        if "name" in plat or set(plat) == {"config"}:
            raise ConfigError(
                "config.platform 不再含 name/config 包装：平台身份写在 exp_ctx.platform，"
                "config.platform 直接放该平台的设置" + _MIGRATE_HINT)
        # 平台自己声明了 params → 严格校验（未知键带近似名提示、类型、枚举、必填）；
        # 没声明（尚未补声明的第三方插件）→ 透传
        from exp_framework.experiment import manifest as mf
        specs = PLATFORM_REGISTRY[pname].declared_params()
        if specs is not None:
            shape_errs += mf.check_values(specs, plat, f"config.platform({pname})")
    else:
        specs = PLATFORM_REGISTRY[pname].declared_params()
        if specs:
            from exp_framework.experiment import manifest as mf
            shape_errs += [e for e in mf.check_values(specs, {}, f"config.platform({pname})") if "缺少必填" in e]
    shape_errs += _transport_errors(conf.get("transport"), pname)
    if shape_errs:
        raise ConfigError("配置键不合法:\n  - " + "\n  - ".join(shape_errs) + _MIGRATE_HINT_CLEAN)

    # precondition 是后端的钩子（backend.precondition()）。打包后端是外部脚本，没有这个钩子——
    # 配了也是空操作；与其静默忽略，不如明说
    _pc = conf.get("precondition") or {}
    _restart_only = bool(_pc.get("restart")) and set(_pc) <= {"restart", "mode"}
    if m is not None and _pc and _pc.get("mode") != "none" and not _restart_only:
        raise ConfigError(
            f"config.precondition 对打包后端 {name!r} 无效：precondition 是后端的钩子，外部脚本没有它，配了也不会执行。"
            f"删除 precondition，或把预处理写进脚本本身（或用 backend.json 的 prepare 钩子脚本）")

    # 轮次 / precondition 模式：解析函数本身就是权威校验（不静默钳位）
    _, _, global_cfg = backend_from_config(cfg)
    try:
        resolve_rounds(global_cfg)
        resolve_precondition_mode(global_cfg)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    errors = sample_config_errors(cfg.get("sample_config"))
    if errors:
        raise ConfigError("sample_config 不合法:\n  - " + "\n  - ".join(errors))

    os_errs = _os_requirement_errors(pname, name, cfg.get("sample_config"), conf.get("precondition"))
    if os_errs:
        raise ConfigError("目标系统不匹配:\n  - " + "\n  - ".join(os_errs))


def _transport_errors(block: Any, pname: str) -> List[str]:
    """config.transport 必须是 {"name": 传输名, ...该传输声明的参数}；名字必须是平台支持的；参数按传输的 params 严格校验。
    不写 = 用平台默认传输（平台 transports 的第一个），没有可校验的东西。"""
    if block is None:
        return []
    if not isinstance(block, dict) or not isinstance(block.get("name"), str) or not block.get("name"):
        return ['config.transport 必须是对象且含 name，例如 {"name": "ssh"}；不写 transport 则用平台默认传输']
    from exp_framework.experiment import manifest as mf
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    from exp_framework.transport import TRANSPORT_REGISTRY
    tname = block["name"]
    if tname not in TRANSPORT_REGISTRY:
        hint = difflib.get_close_matches(tname, list(TRANSPORT_REGISTRY), n=1)
        sugg = f"（是不是 {hint[0]!r}？）" if hint else ""
        return [f"config.transport.name: 未知传输 {tname!r}{sugg}；已注册: {sorted(TRANSPORT_REGISTRY)}"
                + pyplugins.load_errors_note("transport")]
    errs: List[str] = []
    supported = tuple(getattr(PLATFORM_REGISTRY[pname], "transports", ("adb",)))
    if tname not in supported:
        errs.append(f"config.transport.name: 平台 {pname!r} 不支持传输 {tname!r}；支持: {list(supported)}")
    specs = TRANSPORT_REGISTRY[tname].declared_params()
    if specs is not None:
        errs += mf.check_values(specs, {k: v for k, v in block.items() if k != "name"}, f"config.transport({tname})")
    return errs


def _os_requirement_errors(pname: str, backend_name: str, sample_cfg: Any, precondition: Any = None) -> List[str]:
    """后端 / 已启用的采样器声明了 requires_os，而平台的 target_os 不在其中 → 校验阶段就报错（不要跑到一半才失败）。
    precondition.restart 也算：它执行的是 adb reboot 并等 getprop sys.boot_completed，只对安卓目标有意义。"""
    from exp_framework.experiment.experiment import REGISTRY
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    target = getattr(PLATFORM_REGISTRY[pname], "target_os", "android")
    errs: List[str] = []
    _restart_ok = (target == "android"
                   or getattr(PLATFORM_REGISTRY[pname], "supports_restart", False))
    if isinstance(precondition, dict) and precondition.get("restart") and not _restart_ok:
        errs.append(f"config.precondition.restart 需要平台支持重启；平台 {pname!r} 的目标系统是 {target!r} "
                    f"且未声明 supports_restart——删掉 restart")
    need = getattr(REGISTRY.get(backend_name), "requires_os", None)
    if need and target not in need:
        errs.append(f"后端 {backend_name!r} 需要目标系统 {list(need)}，平台 {pname!r} 的目标系统是 {target!r}")
    if isinstance(sample_cfg, dict) and sample_cfg.get("enabled") is not False:
        for key, classes in sampler_config_keys().items():
            section = sample_cfg.get(key)
            if key not in sample_cfg or (isinstance(section, dict) and section.get("enabled") is False):
                continue
            for cls in classes:
                need = getattr(cls, "requires_os", None)
                if need and target not in need:
                    errs.append(f"采样器 {key!r} 需要目标系统 {list(need)}，平台 {pname!r} 的目标系统是 {target!r}")
    return errs


def sample_config_errors(sample_cfg: Any) -> List[str]:
    """校验 sample_config：只允许 enabled / mode / cycle_sample / 已注册采样器的键；
    采样器参数按其清单声明严格校验；用到加载失败的包时报出原因（不静默）。"""
    if sample_cfg is None:
        return []
    if not isinstance(sample_cfg, dict):
        return [f"sample_config 必须是对象，得到 {type(sample_cfg).__name__}"]
    from exp_framework.experiment import manifest as mf
    from exp_framework.experiment.samplers import packaged

    errs: List[str] = []
    keys = sampler_config_keys()
    known = sorted(set(keys) | {"enabled", "mode", "cycle_sample"})
    broken = {_pkg_name(path): msg for path, msg in packaged.DISCOVERY_ERRORS.items()}

    for key, val in sample_cfg.items():
        if key == "enabled":
            if not isinstance(val, bool):
                errs.append(f"sample_config.enabled 应为 boolean，得到 {val!r}")
            continue
        if key == "mode":
            if val not in SAMPLE_MODES:
                errs.append(f"sample_config.mode 应为 {' / '.join(SAMPLE_MODES)}，得到 {val!r}"
                            f"（用 `expf sampling <配置> full|light|off` 切换）")
            continue
        if key == "cycle_sample":
            errs.extend(_cycle_sample_errors(val))
            continue
        if key not in keys:
            if key in broken:
                errs.append(f"sample_config.{key}: 该采样器包加载失败: {broken[key]}")
                continue
            hint = difflib.get_close_matches(key, known, n=1)
            sugg = f"（是不是 {hint[0]!r}？）" if hint else ""
            errs.append(f"sample_config.{key}: 未知采样器{sugg}；已注册: {known}"
                        + pyplugins.load_errors_note("sampler"))
            continue
        if val is not None and not isinstance(val, dict):
            errs.append(f"sample_config.{key} 应为对象（参数表，可为 {{}}），得到 {val!r}")
            continue
        values = val or {}
        if "enabled" in values and not isinstance(values["enabled"], bool):
            errs.append(f"sample_config.{key}.enabled 应为 boolean，得到 {values['enabled']!r}")
        for cls in keys[key]:
            m = getattr(cls, "manifest", None)
            if m is not None:
                errs.extend(mf.validate_values(m, values, f"sample_config.{key}"))
            elif _declared(cls) is not None:               # Python 采样器（含插件）自己声明了 params
                errs.extend(mf.check_values(_declared(cls), values, f"sample_config.{key}",
                                            allow_enabled=True))
    return errs


def _cycle_sample_errors(val: Any) -> List[str]:
    if not isinstance(val, dict):
        return [f"sample_config.cycle_sample 应为对象，得到 {val!r}"]
    errs: List[str] = []
    if "probes" in val:
        errs.append("sample_config.cycle_sample.probes 已移除：每个周期采样源现在是 "
                    "sample_config 下的具名采样器（如 \"vmstat\": {}、\"buddyinfo\": {\"interval_s\": 5}），"
                    "声明（kind/path/parse/out…）挪进了采样器包的清单" + _MIGRATE_HINT)
    for k, v in val.items():
        if k == "probes":
            continue
        if k != "interval_s":
            errs.append(f"sample_config.cycle_sample.{k}: 未知字段；只有 interval_s")
        elif isinstance(v, bool) or not isinstance(v, int) or v < 1:
            errs.append(f"sample_config.cycle_sample.interval_s 应为 >= 1 的整数，得到 {v!r}")
    return errs


def _declared(cls: Any) -> Optional[Dict[str, Dict[str, Any]]]:
    """类上声明的 params（规范化后）；没声明、或不是继承了 Declared 的类（测试桩等）→ None。"""
    fn = getattr(cls, "declared_params", None)
    return fn() if callable(fn) else None


def _pkg_name(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]
