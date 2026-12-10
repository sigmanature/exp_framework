"""Platform 实现包。

内置平台只有 `pixel` 和通用 `linux`；CVD、小米真机这类私有平台以
Python 插件形式放在 `$XDG_CONFIG_HOME/expf/platforms/`（或
`$EXPF_PLUGIN_DIRS`），由下面这次 `pyplugins.load("platform")` 加载，
不随公开仓库分发。

import 本包即触发各 platform 模块的 @register_platform 副作用，将 platform
类注册进 experiment.platform.PLATFORM_REGISTRY。runner 入口应显式 import：
    import exp_framework.platform  # noqa: F401
"""
from . import pixel       # noqa: F401  (register side effect)
from . import linux       # noqa: F401  (register side effect)

from exp_framework.experiment import pyplugins  # noqa: E402  (单文件/目录 Python 插件)

pyplugins.load("platform")

__all__ = ["pixel", "linux"]
