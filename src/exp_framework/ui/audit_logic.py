"""审计面板的显示逻辑：不依赖 Qt，纯函数，可以单测。

面板（audit_panel.py）只负责把这里算好的东西摆出来：
  - 原因码词表：一个原因码 = 一个色调 + 一个短标题 + 一句话说明（含义依据 docs/queue/state-machine.md）
  - 结论：把 状态 / 原因码 / 退出码 / 时长 合成顶部一条“这次运行怎么样了”
  - 时间 / 时长 / 大小的人话格式
  - 文件：路径 → 角色、要不要加载预览
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from exp_framework.ui import palette

# 原因码 -> (色调, 短标题, 一句话说明)。键必须等于 experiment.session.REASON_CODES（tests/test_audit_logic.py 核对）
REASONS: Dict[str, Tuple[str, str, str]] = {
    "ok":               ("good", "正常完成", "运行走完，设备清理干净"),
    "user_stop":        ("warn", "被用户停止", "用户撤销或停止了这次运行（expf cancel / clear / 界面）"),
    "signal":           ("warn", "收到停止信号", "进程收到 SIGINT / SIGTERM（手动 kill 等）后停止"),
    "launch_gate":      ("warn", "启动门禁未通过", "启动前的检查没有通过，实验没有开始"),
    "progress_timeout": ("bad",  "进展停滞超时", "看门狗发现很久没有进展，判定卡住并停止"),
    "device_lost":      ("bad",  "设备离线", "运行过程中设备掉线，或调度器发现 runner 已死且心跳陈旧"),
    "crash":            ("bad",  "运行出错", "运行中抛出了异常"),
    "cleanup_failed":   ("bad",  "清理失败", "跑完了但设备清理失败或有残留，需要人工确认设备是干净的"),
    "sched_failed":     ("bad",  "调度器拉起失败", "调度器连续多次没能拉起 runner"),
    "config_invalid":   ("bad",  "配置不合法", "认领前的配置校验没通过，这次运行没有占用设备"),
}

# run_manifest.json 的 status 取值 -> (色调, 说明)。status 是流程走到哪，不是结局；结局看原因码
STATUS: Dict[str, Tuple[str, str]] = {
    "finished": ("muted", "流程走完"),
    "running": ("good", "运行中"),
    "stopped": ("warn", "被停止"),
    "failed": ("bad", "失败"),
    "error": ("bad", "出错"),
}


def reason_info(code: Any) -> Tuple[str, str, str]:
    """未知原因码也要能显示：中性色、原样显示，不抛异常（老版本的运行目录可能带着现在已经没有的码）。"""
    c = str(code or "")
    return REASONS.get(c, ("muted", c or "未记录", "没有这个原因码的说明（可能是更新或更旧版本写的）" if c else "这次运行没有写结局"))


def status_info(status: Any) -> Tuple[str, str]:
    s = str(status or "")
    return STATUS.get(s, ("muted", s or "未记录"))


# ---------------------------------------------------------------------------------------------
# 格式
# ---------------------------------------------------------------------------------------------

def human_ts(ts: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "-"


def human_duration(seconds: Any) -> str:
    """90 -> 1 分 30 秒；3725 -> 1 小时 2 分；不足 1 秒 -> 小于 1 秒。None / 非数 -> -"""
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return "-"
    if s < 0:
        return "-"
    if s < 1:
        return "小于 1 秒"
    s = int(round(s))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m} 分" if m else f"{h} 小时"
    if m:
        return f"{m} 分 {sec} 秒" if sec else f"{m} 分"
    return f"{sec} 秒"


def human_size(n: Any) -> str:
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "-"
    if v < 1024:
        return f"{int(v)} B"
    for unit in ("KB", "MB", "GB"):
        v /= 1024.0
        if v < 1024 or unit == "GB":
            return f"{v:.1f} {unit}"
    return f"{v:.1f} GB"


# ---------------------------------------------------------------------------------------------
# 结论
# ---------------------------------------------------------------------------------------------

def conclusion(manifest: Dict[str, Any], outcome: Dict[str, Any], exit_code: Optional[str]) -> Dict[str, Any]:
    """顶部结论条的内容。

    结局优先取 state/outcome.json（权威），其次 manifest 里的 outcome、stop_reason.outcome；都没有就说“没有写结局”，
    不去猜。返回 {tone, headline, detail, badges[(文字, 色调)], duration}。
    """
    out = outcome or manifest.get("outcome") or (manifest.get("stop_reason") or {}).get("outcome") or {}
    code = out.get("reason_code") if isinstance(out, dict) else None
    tone, title, explain = reason_info(code)
    status_tone, status_text = status_info(manifest.get("status"))
    dur = out.get("duration_s") if isinstance(out, dict) else None
    if dur is None:
        try:
            dur = float(manifest["end_host_ts"]) - float(manifest["start_host_ts"])
        except (KeyError, TypeError, ValueError):
            dur = None
    badges: List[Tuple[str, str]] = []
    if code:
        badges.append((str(code), tone))
    if exit_code not in (None, ""):
        badges.append((f"退出码 {exit_code}", "good" if str(exit_code).strip() == "0" else "bad"))
    detail_bits = [explain]
    detail = out.get("reason_detail") if isinstance(out, dict) else None
    if detail and str(detail) not in (str(code), "ok", ""):
        detail_bits.append(f"详情：{detail}")
    return {"tone": tone, "headline": title, "detail": "；".join(detail_bits), "badges": badges,
            "status": (status_text, status_tone), "duration": human_duration(dur) if dur is not None else "-"}


# ---------------------------------------------------------------------------------------------
# 文件
# ---------------------------------------------------------------------------------------------

# 超过这个大小的文件，点选时不加载内容，只显示路径和大小（trace 之类动辄几十到几百 MB）
PREVIEW_MAX_BYTES = 2 * 1024 * 1024

# 文件角色的词汇来自框架自己的 artifacts.ROLES（唯一来源，不在界面里再编一份）。这里只决定界面上的顺序和中文名：
# 先给人看结果，其次采样数据，再是输入配置，最后才是证据 / 日志 / 脚本。tests/test_audit_logic.py 核对它覆盖了每个角色。
ROLE_ORDER = ("result", "sample", "config", "evidence", "log", "script", "other")
ROLE_NAME = {"result": "结果", "sample": "采样数据", "config": "配置与输入", "evidence": "结局证据",
             "log": "日志", "script": "脚本", "other": "其它"}


def role_of(relpath: str, roles: Dict[str, str]) -> str:
    """文件角色：artifacts.json 里声明的；没有（目录没有 artifacts.json，或这个文件没被登记）就是 other，不去猜。"""
    return roles.get(relpath) or "other"


def role_rank(role: str) -> int:
    return ROLE_ORDER.index(role) if role in ROLE_ORDER else len(ROLE_ORDER)


def role_name(role: str) -> str:
    return ROLE_NAME.get(role, ROLE_NAME["other"])


def can_preview(size: int) -> bool:
    return size <= PREVIEW_MAX_BYTES


def looks_tabular(relpath: str) -> Optional[str]:
    """csv / tsv 返回分隔符，否则 None。"""
    low = relpath.lower()
    if low.endswith(".csv"):
        return ","
    if low.endswith(".tsv"):
        return "\t"
    return None


def scalar_text(v: Any) -> str:
    """树里一格的文字：标量原样，容器压成一行 JSON（不再是 Python 的 repr）。"""
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def tone_color(tone: str) -> str:
    return palette.fg(tone)
