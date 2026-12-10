"""语义色板：成功 / 失败 / 提醒 / 进行中 / 中性 各用哪个颜色。不依赖 Qt，纯数据。

整个界面凡是表达“好 / 坏 / 在进行 / 没什么”的地方（队列状态、审计结论、原因码徽章、文件角色……）都读这一张表，
不各自写颜色。以前队列面板有一张私有的 `_STATE_COLOR`，审计面板什么颜色都没有，两处各是各的。

前景色沿用队列面板里已经用熟的那几个（运行中绿、失败红、排队蓝、完成灰），底色是同色系的浅色，保证深色文字也可读。
"""
from __future__ import annotations

from typing import Dict, Tuple

# 色调 -> (前景色, 浅底色, 边框色)
TONES: Dict[str, Tuple[str, str, str]] = {
    "good":  ("#1e824c", "#e6f4ec", "#a9d6bd"),     # 成功 / 运行中
    "bad":   ("#be3228", "#fbeae8", "#e8b3ae"),     # 失败 / 崩溃
    "warn":  ("#a15c00", "#fdf1dc", "#e7c88f"),     # 需要留意：被用户停止、被门禁拦下、有警告
    "info":  ("#3c5a99", "#e8eef8", "#b5c4e2"),     # 排队中 / 提示
    "muted": ("#6b7280", "#f3f4f6", "#d4d8df"),     # 已结束且无需关注 / 缺失
}

# 队列项状态 -> 色调（与队列面板原来的 _STATE_COLOR 一一对应）
STATE_TONE: Dict[str, str] = {
    "running": "good", "queued": "info", "pending": "info", "delayed": "info", "claimed": "info",
    "done": "muted", "stopped": "muted",
    "failed": "bad", "cleanup_failed": "bad",
}


def tone_of_state(state: str) -> str:
    return STATE_TONE.get(str(state or ""), "muted")


def fg(tone: str) -> str:
    return TONES.get(tone, TONES["muted"])[0]


def bg(tone: str) -> str:
    return TONES.get(tone, TONES["muted"])[1]


def border(tone: str) -> str:
    return TONES.get(tone, TONES["muted"])[2]
