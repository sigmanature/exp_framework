"""设备候选的纯逻辑（不依赖 Qt，可单测）。

下拉列表 = **当前探测到的设备**（传输自己的 `devices()`，目前 adb 有）+ **历史用过的设备**
（`run_cursor.json` 的 entries 与 `run_cursor_history.json` 的归档项）。

历史记录里没有“传输”字段，但每个 run 都带 `config_path`：读它的 `config.transport.name`
可以精确归类（linux 平台同时支持 ssh 和 local，只靠平台会分不清）；读不到就退回
“平台支持哪些传输”的判断。所有读取都是只读，绝不写 cursor。

这里只产出数据；每项怎么画（绿点/灰点、tooltip）由 `device_combo.py` 决定。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from exp_framework.ui import target_logic as tl

# 从 config_path 里解析出的传输名缓存：(路径 → (mtime, 传输名))。
# 队列里几百个 run 往往指向同一批小 spec；按 mtime 失效，避免每次下拉都读盘。
_SPEC_CACHE: Dict[str, Tuple[float, str]] = {}
_SPEC_CACHE_MAX = 4096


@dataclass(frozen=True)
class DeviceRecord:
    """一个设备标识的汇总使用记录（跨平台合并，按 device 去重）。"""

    device: str
    platforms: Tuple[str, ...] = ()
    transports: Tuple[str, ...] = ()
    runs: int = 0
    last_ts: str = ""
    last_state: str = ""

    @property
    def last_seen_text(self) -> str:
        return format_ts(self.last_ts)


@dataclass(frozen=True)
class DeviceChoice:
    """下拉里的一项：设备标识 + 给人看的次要信息。"""

    serial: str
    online: bool = False
    platforms: Tuple[str, ...] = ()
    transports: Tuple[str, ...] = ()
    runs: int = 0
    last_ts: str = ""
    last_state: str = ""

    @property
    def detail(self) -> str:
        """一行说明（tooltip 用）：在线/历史、平台、传输、次数、最近时间。"""
        parts: List[str] = ["在线（已探测到）" if self.online else "历史设备"]
        if self.platforms:
            parts.append("平台 " + "/".join(self.platforms))
        if self.transports:
            parts.append("传输 " + "/".join(self.transports))
        if self.runs:
            parts.append(f"历史 {self.runs} 次")
        if self.last_ts:
            parts.append("最近 " + format_ts(self.last_ts))
        if self.last_state:
            parts.append(self.last_state)
        return " · ".join(parts)


# ---------------------------------------------------------------- 读取队列历史


def _parse_key(key: str) -> Tuple[str, str]:
    """`platform:device` → (platform, device)。设备名本身可能含冒号（ip:port），只切第一个。"""
    platform, sep, device = str(key or "").partition(":")
    return (platform, device) if sep else ("", platform)


def _run_ts(run: Dict[str, Any]) -> str:
    return str(run.get("finished_at") or run.get("submitted_at") or "")


def _spec_transport(path: str) -> str:
    """config_path → config.transport.name；读不到/没写返回空串。按 mtime 缓存。"""
    if not path:
        return ""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return ""
    cached = _SPEC_CACHE.get(path)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    name = ""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        block = (data.get("config") or {}).get("transport") if isinstance(data, dict) else None
        if isinstance(block, dict):
            name = str(block.get("name") or "")
    except (OSError, ValueError, AttributeError):
        name = ""
    if len(_SPEC_CACHE) > _SPEC_CACHE_MAX:
        _SPEC_CACHE.clear()
    _SPEC_CACHE[path] = (mtime, name)
    return name


def transport_of_spec(platform: str, config_path: str) -> str:
    """这次 run 实际用的传输：spec 里写了就信它，否则取平台的默认传输。"""
    return _spec_transport(str(config_path or "")) or (tl.default_transport(platform) or "")


def _iter_rows(cursor: Optional[Dict[str, Any]],
               history: Optional[Dict[str, Any]]) -> Iterable[Tuple[str, str, Dict[str, Any]]]:
    for entry in ((cursor or {}).get("entries") or {}).values():
        if not isinstance(entry, dict):
            continue
        platform = str(entry.get("platform") or "")
        device = str(entry.get("device") or "")
        if not platform or not device:
            continue
        for run in entry.get("runs") or []:
            if isinstance(run, dict):
                yield platform, device, run
    for item in ((history or {}).get("archived") or []):
        if not isinstance(item, dict):
            continue
        platform, device = _parse_key(item.get("key") or "")
        if platform and device:
            yield platform, device, item


def collect(cursor: Optional[Dict[str, Any]],
            history: Optional[Dict[str, Any]],
            resolve_transport: Optional[Callable[[str, str], str]] = None) -> List[DeviceRecord]:
    """把 cursor + 归档压成“每个设备一行”。resolve_transport(platform, config_path) 决定这次 run 的传输。"""
    acc: Dict[str, Dict[str, Any]] = {}
    for platform, device, run in _iter_rows(cursor, history):
        rec = acc.setdefault(device, {"platforms": [], "transports": [], "runs": 0,
                                     "last_ts": "", "last_state": ""})
        if platform not in rec["platforms"]:
            rec["platforms"].append(platform)
        transport = ""
        if resolve_transport is not None:
            try:
                transport = str(resolve_transport(platform, str(run.get("config_path") or "")) or "")
            except Exception:
                transport = ""
        if transport and transport not in rec["transports"]:
            rec["transports"].append(transport)
        rec["runs"] += 1
        ts = _run_ts(run)
        if _ts_key(ts) >= _ts_key(rec["last_ts"]):
            rec["last_ts"] = ts
            rec["last_state"] = str(run.get("state") or "")
    records = [DeviceRecord(device=d, platforms=tuple(v["platforms"]),
                            transports=tuple(v["transports"]), runs=int(v["runs"]),
                            last_ts=v["last_ts"], last_state=v["last_state"])
               for d, v in acc.items()]
    records.sort(key=lambda r: (_ts_key(r.last_ts), r.runs), reverse=True)
    return records


def load(resolve_transport: Optional[Callable[[str, str], str]] = None
         ) -> Tuple[List[DeviceRecord], List[str]]:
    """读真实的 queue 存储（只读）。返回 (记录, 警告)；文件坏了也把警告带回来，不阻断 UI。"""
    from exp_framework.utils import exp_lock
    warnings: List[str] = []
    try:
        cursor = exp_lock.exp_lock_list()
    except Exception as exc:                      # CursorFormatError / 权限 / 半个文件
        cursor = {}
        warnings.append(f"队列游标读不出来，历史设备可能不全：{exc}")
    try:
        history = exp_lock.read_history()
    except Exception as exc:
        history = {}
        warnings.append(f"归档历史读不出来，更早的设备可能没列出：{exc}")
    return collect(cursor, history, resolve_transport or transport_of_spec), warnings


# ---------------------------------------------------------------- 按传输挑候选


def _platform_supports(platform: str, transport_name: str) -> bool:
    return transport_name in tl.platform_transports(platform)


def record_matches(record: DeviceRecord, transport_name: str) -> bool:
    """这条历史记录是否属于当前传输。有精确传输就按它；没有就按平台声明兜底。"""
    if record.transports:
        return transport_name in record.transports
    return any(_platform_supports(p, transport_name) for p in record.platforms)


def choices(records: Sequence[DeviceRecord], transport_name: str, *,
            live: Sequence[str] = (), exclude: Iterable[str] = ()) -> List[DeviceChoice]:
    """合并“在线”和“历史”：在线按探测顺序在前，历史按最近使用时间倒序。

    exclude 用于排除不属于该传输的固定标识（如 ssh 列表里的 `local`——那是 local 传输的设备名）。
    """
    excluded = {str(x) for x in exclude}
    by_device = {r.device: r for r in records if r.device not in excluded}
    out: List[DeviceChoice] = []
    seen = set()
    for serial in live:
        serial = str(serial).strip()
        if not serial or serial in seen:
            continue
        seen.add(serial)
        rec = by_device.get(serial)
        out.append(DeviceChoice(serial=serial, online=True,
                                platforms=rec.platforms if rec else (),
                                transports=rec.transports if rec else (),
                                runs=rec.runs if rec else 0,
                                last_ts=rec.last_ts if rec else "",
                                last_state=rec.last_state if rec else ""))
    for rec in records:
        if rec.device in seen or rec.device in excluded:
            continue
        if not record_matches(rec, transport_name):
            continue
        seen.add(rec.device)
        out.append(DeviceChoice(serial=rec.device, online=False, platforms=rec.platforms,
                                transports=rec.transports, runs=rec.runs,
                                last_ts=rec.last_ts, last_state=rec.last_state))
    return out


# ---------------------------------------------------------------- 时间


def _ts_key(ts: str) -> float:
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def format_ts(ts: str) -> str:
    """ISO 时间 → 本地 `MM-DD HH:MM`；解析不了就原样返回（空串保持空）。"""
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return str(ts or "")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%m-%d %H:%M")
