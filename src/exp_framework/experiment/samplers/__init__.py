"""内置采样器 + 打包采样器。

import 本包即触发各模块的 @register_sampler 副作用。**启动顺序由各类的 `order` 决定**
（小的先启动，停止时反过来；同值按注册先后）：

    10 tasktime  20 trace  30 simpleperf  40 lock_stat      ← 外部工具，先于所有基线快照
    50 vmstat_snapshot  60 power                            ← 基线快照
    70 具名周期源包（counters/vmstat/buddyinfo/migref/…）    ← 只提供 probe
    80 cycle_sample 引擎                                    ← 汇总 70 的 probe，设备端统一采样
    90 logcat                                               ← 最后

顺序约束：外部工具先于基线快照，这样基线与采样窗口起点对齐；lock_stat 在 vmstat 之前，
它读不到 /proc/lock_stat 就在写任何基线文件之前中止。
"""
from . import tasktime    # noqa: F401
from . import drprof      # noqa: F401
from . import trace       # noqa: F401
from . import simpleperf  # noqa: F401
from . import lock_stat   # noqa: F401
from . import vmstat      # noqa: F401
from . import power       # noqa: F401
from . import cycle       # noqa: F401
from . import logcat      # noqa: F401
from . import packaged

packaged.load_packages()

from exp_framework.experiment import pyplugins  # noqa: E402  (单文件 Python 插件，晚于清单包加载以便报重名)

pyplugins.load("sampler")
