"""打包采样器：由清单（sampler.json）生成的采样器类，和内置 Python 采样器一起注册。

- source 型（声明式内核文件/命令源）：periodic 采样器，自己不启停，只提供 probe，
  由 cycle_sample 引擎统一采样。内置的 counters/vmstat/buddyinfo/thermal/cpufreq/
  pagetypeinfo 和 migref/patch_hits/drop_caches/fragmem 都是这种包（见仓库 samplers/）。
- entry 型（运行一个程序）：见 exec_sampler.py（order 35，外部工具，先于基线快照）。

加载失败的包不静默：错误留在 DISCOVERY_ERRORS，用户在 config 里用到该包时由
validate_config 报出原因。
"""
from __future__ import annotations

from typing import Any, Dict, List, Type

from exp_framework.experiment import manifest as mf
from exp_framework.experiment.sampler import (SAMPLER_REGISTRY, Sampler,
                                              register_sampler)

# sample_config 里有特殊含义的键，不能当包名（enabled = 总开关，mode = 采样模式）
RESERVED_NAMES = frozenset({"enabled", "mode"})

# 包路径 -> 加载失败原因（discover 的结果，import 时填充）
DISCOVERY_ERRORS: Dict[str, str] = {}
# 包名 -> 其清单（成功加载的）
MANIFESTS: Dict[str, mf.Manifest] = {}


def make_source_sampler(m: mf.Manifest) -> Type[Sampler]:
    """source 型清单 → periodic 采样器类。"""

    class PackagedSource(Sampler):
        name = config_key = m.name
        periodic = True
        order = 70
        manifest = m
        requires_root = m.requires_root
        requires_os = m.requires_os
        light = m.light
        outputs = {s["output"]: "sample" for s in m.sources}      # 每个 source 的 output 文件

        @classmethod
        def param_defaults(cls) -> Dict[str, Any]:
            return mf.param_defaults(m)

        @classmethod
        def param_names(cls) -> frozenset:
            return frozenset(m.params or {})

        def start(self) -> None:      # 采样由 cycle_sample 引擎统一启停
            pass

        def stop(self) -> None:
            pass

        def probes(self) -> List[Dict[str, Any]]:
            values = {k: v for k, v in self.cfg.items() if k != "enabled"}
            return mf.to_probes(m, self.name, values)

    PackagedSource.__name__ = f"PackagedSource_{m.name}"
    PackagedSource.__doc__ = m.description
    return PackagedSource


def load_packages() -> None:
    """发现并注册所有包（幂等：重复调用会重新扫描）。"""
    found, errors = mf.discover("sampler")
    DISCOVERY_ERRORS.clear()
    DISCOVERY_ERRORS.update(errors)
    MANIFESTS.clear()
    from exp_framework.experiment.samplers.exec_sampler import make_exec_sampler
    for name, m in found.items():
        if name in RESERVED_NAMES:
            DISCOVERY_ERRORS[str(m.dir)] = (f"包名 {name!r} 是 sample_config 的保留键，包未注册")
            continue
        existing = SAMPLER_REGISTRY.get(name)
        if existing is not None and getattr(existing, "manifest", None) is None:
            DISCOVERY_ERRORS[str(m.dir)] = (f"与已注册的同名采样器 {name!r}（内置或 Python 插件）重名，包未注册"
                                            f"（不静默覆盖）")
            continue
        MANIFESTS[name] = m
        register_sampler(make_source_sampler(m) if m.sources else make_exec_sampler(m))
