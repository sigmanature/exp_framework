"""插件的声明：参数 `params` 与产物 `outputs`（采样器/后端/平台三种 Python 类共用）。

清单型包用 `sampler.json`/`backend.json` 里的 `params`；Python 类用类属性 `params`。词汇完全一样
（type/default/enum/description/items/required，且支持 `"interval_s": 5` 简写），也走同一个
`manifest.normalize_params`，所以校验、默认值、UI 提示、错误信息在两种写法下一致。

声明了 → 严格校验用户写的键值；没声明（`params = None`）→ 不校验、原样透传
（给还没补声明的第三方插件；内置的非 Python-插件类也沿用这个状态）。

`outputs = {匹配模式: 角色}` 声明这个插件往运行目录写哪些文件、各是什么角色（见 artifacts.py）。
没声明 → 它写的文件在索引里是 role=other（不丢，但会提示）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional


class Declared:
    params: Optional[Dict[str, Any]] = None
    outputs: Optional[Dict[str, str]] = None
    # 采样器/后端需要的目标系统（如 ("android",)）；None = 不限。与平台的 target_os 不匹配，校验阶段就报错
    requires_os: Optional[tuple] = None
    _params_norm: Optional[Dict[str, Dict[str, Any]]] = None      # 注册时由 _declare 填充
    _outputs_norm: Optional[Dict[str, str]] = None

    @classmethod
    def _declare(cls, where: str) -> None:
        """注册时规范化声明；写错是程序错误，import 时立刻抛 ManifestError。"""
        cls._params_norm = None
        cls._outputs_norm = None
        if cls.params is not None:
            from exp_framework.experiment import manifest as mf
            cls._params_norm = mf.normalize_params(cls.params, where)
        if cls.outputs is not None:
            from exp_framework.experiment import artifacts
            cls._outputs_norm = artifacts.normalize_outputs(cls.outputs, where)

    @classmethod
    def declared_outputs(cls) -> Dict[str, str]:
        """规范化后的 outputs 声明（没声明 = 空）。"""
        return dict(cls._outputs_norm or {})

    @classmethod
    def declared_params(cls) -> Optional[Dict[str, Dict[str, Any]]]:
        """规范化后的 params 声明；未声明返回 None。"""
        return cls._params_norm

    @classmethod
    def param_defaults(cls) -> Dict[str, Any]:
        specs = cls._params_norm or {}
        return {k: v["default"] for k, v in specs.items() if "default" in v}
