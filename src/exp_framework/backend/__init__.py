"""实验后端实现包。

import 本包即触发各后端模块的 @register 副作用，将后端类注册进
experiment.REGISTRY。runner 入口应显式 import：
    import exp_framework.backend  # noqa: F401
"""
from . import memstress       # noqa: F401  (register side effect)
from . import madvise_pagout  # noqa: F401  (register side effect)
from . import app_swapin      # noqa: F401  (register side effect)
from . import frag_ab         # noqa: F401  (register side effect)
from . import douyin_swipe    # noqa: F401  (register side effect)
from . import prepare_only    # noqa: F401  (register side effect)
from . import idle            # noqa: F401  (register side effect)
from . import packaged        # noqa: F401  (打包后端：扫描 backends/ 目录)

packaged.load_packages()

from exp_framework.experiment import pyplugins  # noqa: E402  (单文件 Python 插件，晚于清单包加载以便报重名)

pyplugins.load("backend")

__all__ = ["memstress", "madvise_pagout", "frag_ab", "douyin_swipe",
           "prepare_only", "idle", "packaged"]
