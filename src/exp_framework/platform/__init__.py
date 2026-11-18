"""Platform 实现包。

import 本包即触发各 platform 模块的 @register_platform 副作用，将 platform
类注册进 experiment.platform.PLATFORM_REGISTRY。runner 入口应显式 import：
    import exp_framework.platform  # noqa: F401
"""
from . import pixel       # noqa: F401  (register side effect)
from . import cvd  # noqa: F401  (register side effect)
from . import private_device    # noqa: F401  (register side effect)
from . import private_device      # noqa: F401  (register side effect)
from . import linux       # noqa: F401  (register side effect)

from exp_framework.experiment import pyplugins  # noqa: E402  (单文件 Python 插件)

pyplugins.load("platform")

__all__ = ["pixel", "cvd", "private_device", "private_device", "linux"]