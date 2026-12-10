"""特权按需：一份配置“需不需要 root”，以及为什么。

以前 runner 一启动就无条件探测特权，没有 root 也没有免密 sudo 就直接退出——哪怕这次只是只读采样。
这对没有真机、想在自己的 Linux 机器上先试一下的人是第一道坎。现在改成：

  1. `needs_root(cfg)` 看这份配置**真的要做什么**，返回理由列表（空 = 不需要 root）；
  2. local / ssh 传输探测不到特权时，在“不需要”的情况下记成 `none` 模式继续；在“需要”的情况下，
     **在改任何东西之前**停下，并把理由说清楚；
  3. adb 传输不变：Android 上读很多节点本来就要 root，而且 `adb root` 的重启时机要稳定。

判定规则（有一条成立就需要）：
  - 配置里有会改设备状态的块：sysctl_nodes / zram / vendor_hooks / boot_params 的应用 / precondition.restart；
  - 平台声明需要（`Platform.needs_root(cfg)`）：linux 平台默认每轮固定 CPU 调频，所以默认需要；
  - 启用的采样器 / 后端声明 `requires_root`（未声明 = 需要；只有确认普通用户就能读的才标 False）。

这是**声明**，不是对设备的探测：声明说“通常不需要”，设备上仍可能读不到（如 /proc/pagetypeinfo 在有的内核上只有 root 能读）。
读不到时各采样器本来就会把失败记下来（成功项失败项都逐条打印），所以最坏情况是“这一项读不到被记录”，不是静默。
"""
from __future__ import annotations

from typing import Any, Dict, List

# 配置里出现这些块就意味着要改设备状态（boot_params 在 runner 里只读核对，不算；`expf apply --boot-params` 另有 root 检查）
_WRITE_BLOCKS = (
    ("sysctl_nodes", "sysctl_nodes（写内核节点）"),
    ("zram", "zram（swapoff / reset / 设容量）"),
    ("vendor_hooks", "vendor_hooks（加载 / 卸载模块、写模块参数）"),
)


def _nonempty(v: Any) -> bool:
    return bool(v)


def needs_root(cfg: Dict[str, Any]) -> List[str]:
    """这份输入配置需要 root 的**全部理由**；空列表 = 不需要。不连设备、不读文件，纯函数。"""
    from exp_framework.experiment.config import backend_from_config, platform_from_config, resolve_sample_config
    from exp_framework.experiment.experiment import REGISTRY
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    from exp_framework.experiment.validation import sampler_config_keys

    reasons: List[str] = []
    name, _bcfg, glob = backend_from_config(cfg)
    pname, pcfg = platform_from_config(cfg)

    for key, label in _WRITE_BLOCKS:
        if _nonempty(glob.get(key)):
            n = len(glob[key]) if hasattr(glob[key], "__len__") else 1
            reasons.append(f"{label}：{n} 项" if key == "sysctl_nodes" else label)
    pc = glob.get("precondition") or {}
    if isinstance(pc, dict) and pc.get("restart"):
        reasons.append("precondition.restart（重启设备）")

    plat = PLATFORM_REGISTRY.get(pname)
    if plat is not None:
        need = plat.needs_root({**plat.param_defaults(), **(pcfg or {})})
        if need:
            reasons.append(f"平台 {pname}：{need}")

    be = REGISTRY.get(name)
    if be is not None and getattr(be, "requires_root", True):
        reasons.append(f"后端 {name}")

    merged = resolve_sample_config(cfg.get("sample_config"))
    if merged.get("enabled"):
        samplers = sampler_config_keys()
        for key, classes in samplers.items():
            sect = merged.get(key)
            if not (isinstance(sect, dict) and sect.get("enabled")):
                continue
            if any(getattr(c, "requires_root", True) for c in classes):
                reasons.append(f"采样器 {key}")
    return reasons


def explain_line(reasons: List[str]) -> str:
    """`expf validate` 里那一行。"""
    if not reasons:
        return "需要 root: 否（只读采样；本机 / ssh 没有 root 或免密 sudo 也能跑）"
    return "需要 root: 是 —— " + "；".join(reasons)


def refusal(reasons: List[str], serial: str, why_unavailable: str) -> str:
    """需要 root 却拿不到时的报错：写明为什么需要、为什么拿不到、怎么办。"""
    return (f"这份配置需要 root，但 {serial} 上拿不到：{why_unavailable}\n"
            "  需要 root 的原因: " + "；".join(reasons) + "\n"
            "  怎么办: 给运行用户配免密 sudo（sudoers 里 NOPASSWD），或用 root 运行，或（ssh）在 transport 里配 password_file；"
            "如果只想先试一下，去掉上面这些块，只留只读采样器即可（`expf explain <名字>` 可查每个的说明）")
