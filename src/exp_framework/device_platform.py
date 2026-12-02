"""设备 → 平台推断（CLI 与 UI 共用）。

平台自己用 `device_products` 声明 `adb devices -l` 的 product（设备代号，
如 oriole / private_device / cvd）。这里只做查表：

  - 有 product 且恰好一个平台声明 → 该平台；
  - 同一 product 被“一个基础平台 + 它的变体插件”同时声明（插件继承基础平台的
    device_products，如 pixel 与 pixel_boot_image 都声明 oriole）→ 基础平台；
    变体只是同一台设备上多做了刷机等动作，设备身份不变；
  - product 没被任何平台声明，或被互不继承的平台抢 → 返回空，不猜；
  - 只有拿不到 product 的离线设备才退回队列历史里的平台。

命令行（devices / status / enqueue / check / apply / sample / run）和 UI 的
设备下拉都走这一份逻辑，避免两边各写一套。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple


def base_platforms(matched: Sequence[str]) -> List[str]:
    """从“都声明了同一 product 的平台”里只留最基础的一层（去掉它们的变体插件）。

    变体（如 pixel_boot_image / private_device_image）都用 `class Variant(Base)` 继承基础平台，
    因而也继承了基础平台的 device_products。设备身份由基础平台决定，变体只是同一台设备上
    多做了刷机等准备动作，所以这里按继承关系把变体剔掉；互不继承的平台会全部留下，
    由调用方当作“判不了”处理。
    """
    import exp_framework.platform  # noqa: F401  (注册副作用)
    from exp_framework.experiment.platform import PLATFORM_REGISTRY

    classes = {name: PLATFORM_REGISTRY.get(name) for name in matched}
    out: List[str] = []
    for name, cls in classes.items():
        if cls is None:
            continue
        if any(other != name and base is not None and issubclass(cls, base)
               for other, base in classes.items()):
            continue
        out.append(name)
    return out


def platform_for_product(product: str) -> str:
    """`adb devices -l` 的 product → 平台。没声明/多平台争用返回空。"""
    import exp_framework.platform  # noqa: F401  (注册副作用)
    from exp_framework.experiment.platform import PLATFORM_REGISTRY

    p = str(product or "").strip().lower()
    if not p:
        return ""
    matched = [
        name for name, cls in PLATFORM_REGISTRY.items()
        if p in {str(x).strip().lower()
                 for x in getattr(cls, "device_products", ())}
    ]
    if len(matched) == 1:
        return matched[0]
    # 多个平台声明同一 product：先按继承关系收敛到基础平台
    # （pixel 与插件 pixel_boot_image 都声明 oriole → pixel；private_device 与 private_device_image → private_device）。
    bases = base_platforms(matched)
    if len(bases) == 1:
        return bases[0]
    # 剩下的互不继承（不是同一类设备）：只有平台名与 product 完全相同时才敢选它。
    if p in matched:
        return p
    return ""


def platform_compatible_with(name: str, hint: str) -> bool:
    """判断平台 name 是否与推断结果 hint 属于同一类设备。

    用于配置显式写了变体平台（如 private_device_image）时：只要该变体声明的 product
    映射回同一个基础平台，就允许继续，不改写用户显式写的平台名。
    """
    import exp_framework.platform  # noqa: F401  (注册副作用)
    from exp_framework.experiment.platform import PLATFORM_REGISTRY

    cls = PLATFORM_REGISTRY.get(str(name or ""))
    if cls is None or not hint:
        return False
    for product in getattr(cls, "device_products", ()):
        if platform_for_product(str(product)) == hint:
            return True
    return False


def adb_device_infos(adb_bin: Optional[str] = None) -> List[Dict[str, str]]:
    """`adb devices -l` 的结构化结果（serial/state/product/model/...）。"""
    from exp_framework.transport import create_transport

    cfg = {"adb_bin": adb_bin} if adb_bin else None
    return create_transport("adb", cfg).device_info()


def infer_platform(serial: str, infos: Optional[Sequence[Dict[str, str]]] = None
                   ) -> Tuple[str, str]:
    """(平台, 依据)。依据为 "product"；判不了返回 ("", "")。

    infos 不给时现跑一次 `adb devices -l`；adb 不可用/失败也返回空，不抛错。
    """
    serial = str(serial or "").strip()
    if not serial:
        return "", ""
    if infos is None:
        try:
            infos = adb_device_infos()
        except Exception:
            return "", ""
    for info in infos:
        if str(info.get("serial") or "").strip() != serial:
            continue
        product = str(info.get("product") or "").strip()
        if not product:
            return "", ""
        mapped = platform_for_product(product)
        return (mapped, "product") if mapped else ("", "product")
    return "", ""


def platform_for_serial(serial: str, explicit: Optional[str] = None,
                        rows: Optional[Sequence[Dict[str, Any]]] = None
                        ) -> Optional[str]:
    """显式平台 > 在线 product 推断 > 队列历史里唯一出现过的平台。

    都没有返回 None（调用方决定是报错还是让用户加 --platform）。
    """
    if explicit:
        return str(explicit)
    hint, _source = infer_platform(serial)
    if hint:
        return hint
    if rows is None:
        from exp_framework.utils.exp_lock import exp_lock_iter_runs
        rows = exp_lock_iter_runs(device=str(serial))
    platforms = {r.get("platform") for r in rows if r.get("platform")}
    return platforms.pop() if len(platforms) == 1 else None


def apply_device_platform(cfg: Dict[str, Any], serial: str) -> Optional[str]:
    """按设备推断平台并写进 config.exp_ctx.platform；冲突返回错误文案。

    - 配置里没写平台 → 推断出来就补上（CLI 不再要求手填）；
    - 配置里写了、设备也能确定属于另一个平台 → 报错，绝不把 Pixel 的节点写到别的机器；
    - 设备 product 未声明（推断为空）→ 不拦，保留配置值。
    非 adb 传输不参与 product 推断。
    """
    conf = cfg.get("config") if isinstance(cfg, dict) else None
    if not isinstance(conf, dict):
        return None
    tr = conf.get("transport") or {}
    tr_name = str(tr.get("name") or "") if isinstance(tr, dict) else ""
    if tr_name and tr_name != "adb":
        return None
    ctx = conf.setdefault("exp_ctx", {})
    declared = str(ctx.get("platform") or "")
    hint, _source = infer_platform(serial)
    if not hint:
        return None
    if declared and declared != hint:
        if platform_compatible_with(declared, hint):
            # 显式写的变体平台（如 private_device_image）与基础平台同源，保留用户选择。
            return None
        return (f"设备 {serial} 的 product 推断为 {hint} 平台，"
                f"但配置 exp_ctx.platform={declared}；请改配置或换设备")
    ctx["platform"] = hint
    return None
