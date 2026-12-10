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
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from exp_framework.ui import target_logic as tl

# 能从设备标识本身确定的结构性规则（判不了就留空，交给用户）：
#   - adb 的 127.0.0.1/localhost/::1:端口 = 本机 adb 代理：查声明了 Cap.ADB_LOOPBACK 的平台
#     （仅当拿不到 `adb devices -l` 的 product 时兜底）
#   - ssh 的 user@host = 平台自己声明 default_for 的那个；local 传输同理
# 设备→平台的判定走平台自己声明的 `device_products`（product 字段，如 oriole/raven），
# 不拿序列号或 model 猜，也不在通用代码里写平台名。
_LOOPBACK_ADB_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]|::1):\d+$", re.IGNORECASE)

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
    # 在线设备从 `adb devices -l` 拿到的信息；离线设备为空
    product: str = ""
    model: str = ""
    # 平台推断：hint 为空 = 判不了（用户自己负责）；source ∈ product/history/loopback/ssh/local
    platform_hint: str = ""
    platform_source: str = ""

    @property
    def detail(self) -> str:
        """一行说明（tooltip 用）：在线/历史、型号、平台、传输、次数、最近时间。"""
        parts: List[str] = ["在线（已探测到）" if self.online else "历史设备（未探测在线）"]
        identity = " · ".join(x for x in (self.model, self.product) if x)
        if identity:
            parts.append(identity)
        if self.platforms:
            parts.append("平台 " + "/".join(self.platforms))
        elif self.platform_hint:
            parts.append("平台 " + self.platform_hint + "（按 product 推断）")
        elif self.platform_source == "product" and self.product:
            parts.append(f"平台未识别（product {self.product}）")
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


def platform_hint(device: str, transport_name: str, known: Iterable[str] = (), *,
                  product: str = "", model: str = "") -> Tuple[str, str]:
    """(平台, 依据)。判不了返回 ("", "")——调用方不要替用户做决定。

    adb 的平台只认 `adb devices -l` 的 product（查平台声明的 device_products）：
    oriole→pixel。拿不到 product 的离线设备才退回历史；连历史也没有时，
    由声明了 Cap.ADB_LOOPBACK 的平台（本机 adb 代理）兜底。
    能拿到 product 但不匹配任何平台时**不**用序列号/历史去猜，交给用户。
    """
    from exp_framework.experiment.platform import (Cap, default_platform_for,
                                                   platforms_with)
    device = str(device or "").strip()
    if not device:
        return "", ""
    known_list = tuple(str(p) for p in known if p)
    if transport_name == "adb":
        if product:
            mapped = tl.platform_for_product(product)
            return (mapped, "product") if mapped else ("", "product")
        if _LOOPBACK_ADB_RE.match(device):
            for name in platforms_with(Cap.ADB_LOOPBACK, transport="adb"):
                return name, "loopback"
        if len(set(known_list)) == 1:
            return known_list[0], "history"
        return "", ""
    if transport_name == "ssh":
        if len(set(known_list)) == 1:
            return known_list[0], "history"
        default = default_platform_for("ssh")
        return (default, "ssh") if default else ("", "")
    if transport_name == "local":
        if len(set(known_list)) == 1:
            return known_list[0], "history"
        default = default_platform_for("local")
        return (default, "local") if default else ("", "")
    return "", ""


def _matches_platform(platform: str, hint: str, source: str, known: Tuple[str, ...]) -> bool:
    """候选是否属于当前平台。判不了（hint 空且无历史）时保留，由用户决定。"""
    if not platform:
        return True
    if hint:
        return hint == platform
    if source == "product":
        return True                     # product 已知但不匹配平台：unknown，不能替用户排除
    if known:
        return platform in known
    return True


def choices(records: Sequence[DeviceRecord], transport_name: str, *,
            live: Sequence[Any] = (), exclude: Iterable[str] = (),
            platform: str = "") -> List[DeviceChoice]:
    """合并“在线”和“历史”：在线按探测顺序在前，历史按最近使用时间倒序。

    live 的元素可以是 serial 字符串，也可以是 `adb devices -l` 的结构化 dict。
    platform 非空时只保留“能确定属于该平台”的候选；unknown 一律保留。
    exclude 用于排除不属于该传输的固定标识（如 ssh 列表里的 `local`）。
    """
    excluded = {str(x) for x in exclude}
    by_device = {r.device: r for r in records if r.device not in excluded}
    out: List[DeviceChoice] = []
    seen = set()
    for item in live:
        meta = dict(item) if isinstance(item, dict) else {"serial": str(item)}
        serial = str(meta.get("serial") or "").strip()
        if not serial or serial in seen:
            continue
        rec = by_device.get(serial)
        known = rec.platforms if rec else ()
        hint, source = platform_hint(serial, transport_name, known,
                                     product=str(meta.get("product") or ""),
                                     model=str(meta.get("model") or ""))
        if not _matches_platform(platform, hint, source, known):
            continue
        seen.add(serial)
        out.append(DeviceChoice(serial=serial, online=True,
                                platforms=known,
                                transports=rec.transports if rec else (),
                                runs=rec.runs if rec else 0,
                                last_ts=rec.last_ts if rec else "",
                                last_state=rec.last_state if rec else "",
                                product=str(meta.get("product") or ""),
                                model=str(meta.get("model") or ""),
                                platform_hint=hint, platform_source=source))
    for rec in records:
        if rec.device in seen or rec.device in excluded:
            continue
        if not record_matches(rec, transport_name):
            continue
        hint, source = platform_hint(rec.device, transport_name, rec.platforms)
        if not _matches_platform(platform, hint, source, rec.platforms):
            continue
        seen.add(rec.device)
        out.append(DeviceChoice(serial=rec.device, online=False, platforms=rec.platforms,
                                transports=rec.transports, runs=rec.runs,
                                last_ts=rec.last_ts, last_state=rec.last_state,
                                platform_hint=hint, platform_source=source))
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
