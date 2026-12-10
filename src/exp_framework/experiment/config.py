"""配置加载与解析（输入 config -> 后端参数 + 采样配置），运行时清单写入。

术语：
  config          输入配置（用户修改的参数），见 $XDG_CONFIG_HOME/expf/configs/*.json
  run_manifest.json  运行时清单（框架生成的结果档案，输出到实验目录）

组装模型（Kustomize 式分层合成）：
  ① 默认层      采样器自己声明的参数默认值 + 内置 default_sample_config.json
                （只放参数默认值，**不含任何开关**）
  ② 实验层      manifest 的 sample_config（列出的采样器才启用，deep_merge 合成）
  ③ CLI 覆盖    现有 argparse 覆盖（config 层，见 runner._global_overrides）
  ④ 运行时清单  run_manifest.json（产物：合成后完整配置）

config 顶层结构：
{
  "serial": "SERIAL_PLACEHOLDER",
  "config": {
    "counters": [...],
    "interval_s": 60,
    "backend": {"name": "memstress", "config": { ...后端私有参数... }}
  },
  "sample_config": {
    "vmstat": {...}, "counters": {...}, "buddyinfo": {...},   # 周期采样源（具名包）
    "tasktime": {...}, "trace": {...}, "lock_stat": {...}, "power": {}
  }
}

采样器 = 具名单元（内置 Python 类或 samplers/<名>/sampler.json 包），键存在即启用。
周期采样源由 cycle_sample 引擎统一采样，见 utils/cycle_sample.py。

采样模式（sample_config.mode，expf sampling 命令切换）：
  full   按配置启用列出的全部采样器（缺省，老配置行为不变）
  light  只保留声明 light=True 的采样器，并固定保留 vmstat
  off    整轮不采样（等价于旧的 sample_config.enabled=false）
"""
import json
import re
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from exp_framework.utils.config_utils import deep_merge

_DEFAULT_SAMPLE_CONFIG_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "default_sample_config.json")


def load_default_sample_config() -> Dict[str, Any]:
    """读框架默认采样配置模板（default_sample_config.json）。"""
    return json.loads(_DEFAULT_SAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))


def sampler_config_keys() -> Dict[str, list]:
    """sample_config 里属于采样器的键 → 使用该键的采样器类列表（按启动顺序）。"""
    from exp_framework.experiment import samplers  # noqa: F401  (注册副作用)
    from exp_framework.experiment.sampler import ordered_samplers
    out: Dict[str, list] = {}
    for cls in ordered_samplers():
        # cycle_sample 是周期采样引擎的参数段（引擎级默认间隔），不是可选采样器
        if cls.config_key and cls.config_key != "cycle_sample":
            out.setdefault(cls.config_key, []).append(cls)
    return out


SAMPLE_MODES = ("full", "light", "off")
# 轻采样固定保留的采样器（配置没列出也补上；显式 enabled:false 时尊重用户）
LIGHT_FORCED_KEYS = ("vmstat",)


def sample_mode_of(sample_cfg: Optional[Dict[str, Any]]) -> str:
    """有效采样模式：sample_config.mode，缺省 full。

    `enabled: false` 是更早的总开关，优先级最高（等价于 off），老配置行为不变。
    非法 mode 不在这里报错（sample_config_errors 负责），按 full 处理。
    """
    cfg = sample_cfg or {}
    if cfg.get("enabled") is False:
        return "off"
    mode = cfg.get("mode") or "full"
    return mode if mode in SAMPLE_MODES else "full"


def resolve_sample_config(sample_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """合并实验的 sample_config，得到"有效采样配置"。

    采样器是否启用**只看实验 config 里有没有列出它**：键存在即启用，写
    `enabled: false` 关闭，不写就是关闭。默认层从不决定开关，只提供参数默认值。
    合并结果对每个采样器都显式写出 enabled，进 run_manifest.json，事后可审计。

    采样模式叠加在"键存在即启用"之上：
      full   不变（老配置的缺省值）
      light  关闭所有没声明 light 的采样器；vmstat 即使没列出也补上
             （配置里显式写 vmstat.enabled=false 时尊重用户）
      off    等价于 enabled:false，由 runner 整轮跳过采样

    参数三层（后者覆盖前者）：采样器自己声明的默认值 < default_sample_config.json
    < 实验 config。周期源的采样间隔沿用旧语义：用户显式写的 > 用户设的
    cycle_sample.interval_s > 默认层 > 引擎默认。
    """
    user = dict(sample_cfg or {})
    mode = sample_mode_of(user)
    tpl = {k: v for k, v in load_default_sample_config().items()
           if not str(k).startswith("_")}
    cyc_user = user.get("cycle_sample") or {}
    user_global = int(cyc_user.get("interval_s", 0) or 0) or None

    merged: Dict[str, Any] = {"enabled": mode != "off", "mode": mode,
                              "cycle_sample": deep_merge(tpl.get("cycle_sample", {}),
                                                         cyc_user)}
    keys = sampler_config_keys()
    # 实验里列出的键按用户顺序放前面（cmd/stream 型源的相对顺序有语义），其余随后
    ordered = [k for k in user if k in keys] + [k for k in keys if k not in user]
    for key in ordered:
        classes = keys[key]
        section: Dict[str, Any] = {}
        for cls in classes:
            section = deep_merge(section, cls.param_defaults())
        section = deep_merge(section, tpl.get(key) or {})
        listed = key in user
        u = user.get(key) if isinstance(user.get(key), dict) else {}
        section = deep_merge(section, u)
        # extra_keys：在有效 keys（默认表，或用户自己写的 keys）基础上追加，去重、保持顺序。
        # 解决“默认 300+ 项，想多采 1 项却要把整张表抄一遍”；合并后 extra_keys 已并入 keys，不再单独存在。
        extra = section.pop("extra_keys", None)
        if extra:
            base = list(section.get("keys") or [])
            section["keys"] = base + [k for k in extra if k not in base]
        section["enabled"] = bool(listed and u.get("enabled", True))
        # 轻采样：没声明 light 的采样器本轮关闭（定义与参数都保留，切回 full 即恢复）
        if mode == "light" and not any(getattr(c, "light", False) for c in classes):
            section["enabled"] = False
        if (listed and user_global and "interval_s" not in u
                and any(c.periodic and "interval_s" in c.param_names()
                        for c in classes)):
            section["interval_s"] = user_global
        merged[key] = section
    # 轻采样固定保留 vmstat：配置没列也补上；显式 enabled:false 时尊重用户选择。
    added: List[str] = []
    if mode == "light":
        for key in LIGHT_FORCED_KEYS:
            if not merged.get(key):
                continue
            raw = user.get(key)
            if isinstance(raw, dict) and raw.get("enabled") is False:
                continue
            if not merged[key].get("enabled"):
                merged[key]["enabled"] = True
                added.append(key)
    if added:
        merged["light_added"] = added
    # 未识别的键原样保留（validate_config 负责报错，这里不静默丢弃）
    for key, val in user.items():
        if key not in merged:
            merged[key] = val
    return merged


# ---- 配置加载 / backend 解析 ----

def parse_delay(value: Any) -> int:
    """实验启动延时（秒）。配置顶层 "delay" 或 `expf enqueue --delay`。

    接受：数字（秒）或字符串 "<n>[s|m|h]"（如 "90", "90s", "40m", "1.5h"）。
    None/""/0 -> 0（不延时）。格式错误 -> ValueError（不静默忽略）。
    """
    if value is None or value == "" or value == 0:
        return 0
    if isinstance(value, bool):
        raise ValueError(f"delay must be seconds or '<n>[s|m|h]', got {value!r}")
    if isinstance(value, (int, float)):
        secs = float(value)
    else:
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*", str(value))
        if not m:
            raise ValueError(
                f"delay must be seconds or '<n>[s|m|h]', got {value!r}")
        secs = float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]
    if secs < 0:
        raise ValueError(f"delay must be >= 0, got {value!r}")
    return int(round(secs))


def load_config(path: str) -> Dict[str, Any]:
    """读取输入 config 文件（JSON）。"""
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---- 多 round / precondition 编排（框架层，与后端无关）----

DEFAULT_ROUNDS = 1
PRECONDITION_MODES = ("once", "per_round")


def resolve_rounds(global_cfg: Dict[str, Any]) -> int:
    """轮次：config["config"]["rounds"]；未指定默认1（只能写在配置里，没有 CLI 覆盖）。

    rounds=1 保持旧行为（单一实验目录，无 round_* 子目录）。
    rounds < 1 或非整数值 -> ValueError（不静默钳位，防止配置错误被掩盖）。
    """
    value = global_cfg.get("rounds", DEFAULT_ROUNDS)
    if value is None or isinstance(value, bool):
        raise ValueError(f"config.config.rounds must be an int >= 1, got {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"config.config.rounds must be an int >= 1, got {value!r}")
    try:
        rounds = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"config.config.rounds must be an int >= 1, got {value!r}") from None
    if rounds < 1:
        raise ValueError(f"config.config.rounds must be an int >= 1, got {value!r}")
    return rounds


def resolve_precondition_mode(global_cfg: Dict[str, Any]) -> Optional[str]:
    """precondition 调度模式：config["config"]["precondition"]["mode"]。

    返回 None 表示不启用 precondition（无 precondition 块或 mode 为 "none"）。
    块存在且未写 mode 时默认 "once"（所有轮次只打碎一次）。
    想禁用 precondition 时删除整个块即可（mode: null 视为未写）。
    """
    if "precondition" not in global_cfg:
        return None
    block = global_cfg["precondition"]
    if not isinstance(block, dict):
        raise ValueError(f"config.config.precondition must be a dict, got {block!r}")
    mode = block.get("mode")
    if not mode:
        return "once"
    return None if str(mode) == "none" else _validate_mode(str(mode))


def _validate_mode(mode: str) -> str:
    if mode not in PRECONDITION_MODES:
        raise ValueError(
            f"precondition.mode must be one of {PRECONDITION_MODES} "
            f"(or none to disable), got {mode!r}")
    return mode


# ---- platform / backend 解析（case x platform 两轴）----

def platform_from_config(config: Dict[str, Any]) -> Tuple[str, dict]:
    """从 config 解析 (platform_name, platform_cfg)。

    平台身份**只有一个来源**：config.exp_ctx.platform（同时也是队列分片键）。
    config.platform 是该平台自己的设置（扁平对象，如 cooldown/lock_freq/CVD 参数），
    不再含 name；缺省为空设置——不替用户补任何隐式行为（旧版会按后端名悄悄给
    memstress 打开冷却+锁频，已移除，需要就显式写）。
    """
    cfg = config.get("config", {})
    name = (cfg.get("exp_ctx") or {}).get("platform")
    if not name:
        raise ValueError("config.exp_ctx.platform 缺失（平台身份的唯一来源）")
    return name, dict(cfg.get("platform") or {})


def backend_from_config(config: Dict[str, Any]) -> Tuple[str, dict, dict]:
    """从 config 解析 (backend_name, backend_config, global_config)。

    global_config = config["config"] 去掉 "backend"/"platform"/"transport" 后的
    全局/采样参数（platform、transport 块由各自的轴消费，不属全局参数）。
    """
    cfg = config.get("config", {})
    backend = cfg.get("backend") or {}
    name = backend.get("name")
    backend_cfg = backend.get("config", {}) or {}
    global_cfg = {k: v for k, v in cfg.items()
                  if k not in ("backend", "platform", "transport")}
    return name, backend_cfg, global_cfg


# ---- 运行时清单（run_manifest.json）----

def new_run_manifest(serial: str, config: Dict[str, Any]) -> Dict[str, Any]:
    """由输入 config 生成运行时清单骨架。配置顶层的 name 一并带上，作为这次实验的标题。"""
    manifest = {
        "serial": serial,
        "start_host_ts": int(__import__("time").time()),
        "status": "running",
        "config": config.get("config", {}),
        "sample_config": config.get("sample_config", {}),
    }
    if config.get("name"):
        manifest["name"] = config["name"]
    return manifest


def write_run_manifest(manifest: Dict[str, Any], path: Path) -> None:
    """写 run_manifest.json（幂等，多次调用覆盖）。"""
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
