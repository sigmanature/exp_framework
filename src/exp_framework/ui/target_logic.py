"""“测试目标”选择的纯逻辑（不依赖 Qt，可单测）。

用户在 UI 里先选**怎么到达设备**（卡片：ADB / SSH / 本机 / 插件传输），再填设备标识，再选平台：

  - 平台列表按所选传输过滤（平台声明自己支持哪些传输：`Platform.transports`）；
  - 设备输入随传输变化（adb：下拉 + 刷新；ssh：`user@host`；本机：固定）；
  - 不是默认的选择（或带了参数）才会写进 `config.transport`——选默认就不写，模板保持干净；
  - “连接选项…”里的字段由传输自己的 `params` 声明生成（插件传输自动有）；
  - “测试连接”只读，原因写明。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

# 卡片顺序：内置三种在前，插件按名字排在后面
BUILTIN_ORDER = ("adb", "ssh", "local")


@dataclass(frozen=True)
class CardInfo:
    name: str
    title: str
    caption: str
    note: str = ""            # 橙色小字：比如“暂无平台支持”


@dataclass(frozen=True)
class DeviceHint:
    placeholder: str
    tooltip: str
    show_refresh: bool         # 只有 adb 能枚举设备
    fixed: Optional[str] = None  # 本机：设备标识固定


TITLES = {"adb": "ADB", "ssh": "SSH", "local": "本机"}
NO_PLATFORM_NOTE = "暂无平台支持"
NO_PLATFORM_HINT = "还没有已注册的平台声明支持这种传输：需要写一个平台插件（Platform.transports），见 docs/spec/transport.md"


def _registries():
    import exp_framework.platform  # noqa: F401  (注册副作用)
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    from exp_framework.transport import TRANSPORT_REGISTRY
    return PLATFORM_REGISTRY, TRANSPORT_REGISTRY


def transport_names() -> List[str]:
    _, transports = _registries()
    extra = sorted(n for n in transports if n not in BUILTIN_ORDER)
    return [n for n in BUILTIN_ORDER if n in transports] + extra


def platforms_supporting(transport_name: str) -> List[str]:
    """支持该传输的平台（注册顺序）。"""
    platforms, _ = _registries()
    return [n for n, cls in platforms.items() if transport_name in tuple(getattr(cls, "transports", ("adb",)))]


def platform_transports(platform: str) -> Tuple[str, ...]:
    """平台声明的传输（第一个是默认）；不认识的平台返回空。"""
    platforms, _ = _registries()
    cls = platforms.get(platform)
    return tuple(getattr(cls, "transports", ("adb",))) if cls is not None else ()


def platform_for_product(product: str) -> str:
    """`adb devices -l` 的 product（设备代号）→ 平台。没声明/没匹配返回空。

    平台自己声明 `device_products`（pixel 是 oriole/raven/…，cvd 是 cvd/…）；
    UI 只做查表，不拿 model/序列号猜。
    """
    p = str(product or "").strip().lower()
    if not p:
        return ""
    platforms, _ = _registries()
    matched = []
    for name, cls in platforms.items():
        products = {str(x).strip().lower() for x in getattr(cls, "device_products", ())}
        if p in products:
            matched.append(name)
    return matched[0] if len(matched) == 1 else ""      # 多个平台抢同一个 product = 判不了


def default_transport(platform: str) -> Optional[str]:
    """平台的默认传输（transports 的第一个）；平台不认识返回 None。"""
    options = platform_transports(platform)
    return options[0] if options else None


def cards() -> List[CardInfo]:
    """每种已注册传输一张卡：标题、一句话说明（传输自己的 description）、没有平台支持时的提醒。"""
    _, transports = _registries()
    out = []
    for name in transport_names():
        cls = transports[name]
        note = "" if platforms_supporting(name) else NO_PLATFORM_NOTE
        out.append(CardInfo(name, TITLES.get(name, name), getattr(cls, "description", "") or "", note))
    return out


def device_hint(transport_name: str) -> DeviceHint:
    if transport_name == "adb":
        return DeviceHint("adb 序列号，或无线的 ip:端口", "adb 序列号（USB）或 ip:端口（无线 adb）；⟳ 列出 adb devices", True)
    if transport_name == "ssh":
        return DeviceHint("user@host", "SSH 登录的 user@host（或 ~/.ssh/config 里的别名）", False)
    if transport_name == "local":
        return DeviceHint("local", "本机测试：设备标识固定为 local", False, fixed="local")
    return DeviceHint("设备标识", f"该传输（{transport_name}）定义的设备标识", False)


def transport_block(name: str, settings: Mapping[str, Any], platform: str) -> Optional[Dict[str, Any]]:
    """要写进 config.transport 的块；是平台默认且没有参数就返回 None（不写，模板保持干净）。"""
    clean = {k: v for k, v in settings.items() if v not in (None, "")}
    if not clean and name == default_transport(platform):
        return None
    return {"name": name, **clean}


def split_template_transport(data: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str], Dict[str, Any]]:
    """载入模板时把 config.transport 从数据里取走（返回 (去掉 transport 的数据, 名字或 None, 参数)）。
    之后由“测试目标”区域独占它：配置树里不再有一份会和它打架的拷贝。"""
    config = data.get("config")
    block = config.get("transport") if isinstance(config, dict) else None
    if not isinstance(block, dict) or not block.get("name"):
        return data, None, {}
    stripped = dict(data)
    stripped["config"] = {k: v for k, v in config.items() if k != "transport"}
    return stripped, str(block["name"]), {k: v for k, v in block.items() if k != "name"}


# ---------------------------------------------------------------- “连接选项…”由声明生成

@dataclass(frozen=True)
class OptionField:
    key: str
    type: str                 # string | integer | boolean | number
    description: str
    default: Any = None
    secret_path: bool = False  # password_file 这类：值是文件路径（提示别把密码本身写进来）


def option_fields(transport_name: str) -> List[OptionField]:
    _, transports = _registries()
    specs = transports[transport_name].declared_params() or {}
    out = []
    for key, spec in specs.items():
        if spec.get("type") not in ("string", "integer", "boolean", "number"):
            continue
        out.append(OptionField(key, spec["type"], spec.get("description", ""), spec.get("default"),
                               secret_path=key.endswith("_file") and "password" in key))
    return out


def validate_options(transport_name: str, settings: Mapping[str, Any]) -> List[str]:
    """用传输自己的声明校验（与 expf validate 同一份）。"""
    from exp_framework.experiment import manifest as mf
    _, transports = _registries()
    specs = transports[transport_name].declared_params()
    return mf.check_values(specs, dict(settings), f"transport({transport_name})") if specs is not None else []


# ---------------------------------------------------------------- 测试连接

def connection_test(transport_name: str, settings: Mapping[str, Any], serial: str) -> Tuple[bool, str]:
    """“测试连接”：只读自检，返回 (成功?, 给人看的一行)。不绑定全局传输，不改设备状态；耗时一并给出。"""
    from exp_framework.transport import create_transport
    if not serial:
        return False, "设备标识为空：先填设备（adb 序列号 / user@host）"
    problems = validate_options(transport_name, settings)
    if problems:
        return False, "; ".join(problems)
    t0 = time.monotonic()
    try:
        lines = create_transport(transport_name, dict(settings)).check_connection(serial)
    except Exception as exc:                      # 任何原因都要说出来，不吞
        return False, f"{type(exc).__name__}: {exc}"[:400]
    return True, " · ".join(lines) + f"（{time.monotonic() - t0:.1f}s）"
