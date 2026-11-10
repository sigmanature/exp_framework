"""Periodic /proc/vmstat capture for kswapd + direct reclaim monitoring."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from exp_framework import transport


def read_vmstat(serial: str, *, keys: Optional[Sequence[str]] = None) -> Dict[str, int]:
    """Read /proc/vmstat filtered to `keys`（keys=None 时读全部数值行）。

    **读失败抛 RuntimeError，不返回 {}**：此前吞掉所有异常返回空字典，起止快照会静默写出
    `vmstat_start.json = {}`，实验照跑，derive_metrics 拿空快照算出全 0 的指标，没人知道。
    读到但没有任何数值行（输出为空/被截断）同样视为失败；只有“读到了、但没有所请求的 key”才返回缺 key 的字典。"""
    wanted = list(keys) if keys else None
    try:
        out = transport.shell_root(serial, "cat /proc/vmstat", timeout_s=15, tty=True, check=True)
    except Exception as exc:
        raise RuntimeError(f"读取 /proc/vmstat 失败（{serial}）: {type(exc).__name__}: {exc}") from exc
    result: Dict[str, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and (wanted is None or parts[0] in wanted):
            try:
                result[parts[0]] = int(parts[1])
            except ValueError:
                pass
    if not any(len(ln.split()) == 2 for ln in out.splitlines()):
        raise RuntimeError(f"读取 /proc/vmstat 失败（{serial}）：命令成功但没有任何 `key value` 行"
                           f"（输出 {out[:80]!r}），通常是权限被拒或输出被截断")
    return result


def derive_vmstat_csv(raw_csv: Path, out_csv: Path) -> int:
    rows: List[Dict[str, str]] = []
    with raw_csv.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(row)

    if len(rows) < 2:
        return 0

    def _int_or_none(v):
        try:
            return int(str(v).strip())
        except (TypeError, ValueError):
            return None

    # 某些采样点可能因设备忙/权限瞬时失败而整行空；不能因为首行空就把列全丢掉，
    # 也不能让 int("") 把整轮 finalize 打断（真机 1A 上暴露）。
    numeric_cols = []
    for c in rows[0]:
        if c == "host_ts":
            continue
        vals = [_int_or_none(r.get(c)) for r in rows]
        if any(v is not None for v in vals):
            numeric_cols.append(c)
    fieldnames = ["host_ts", "dt_s"] + [f"d_{k}" for k in numeric_cols]
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for i in range(1, len(rows)):
            prev, cur = rows[i - 1], rows[i]
            dt = (_int_or_none(cur.get("host_ts")) or 0) - (_int_or_none(prev.get("host_ts")) or 0)
            derived = {"host_ts": cur.get("host_ts", ""), "dt_s": dt}
            for k in numeric_cols:
                a = _int_or_none(prev.get(k))
                b = _int_or_none(cur.get(k))
                derived[f"d_{k}"] = (b - a) if a is not None and b is not None else ""
            w.writerow(derived)

    return len(rows) - 1


# ------------------------------------------------------------------ gate 预检

def verify(config: dict) -> list:
    """vmstat keys 校验（gate 预检）：复用 read_vmstat。

    config 约定：config["sample_config"]["vmstat"]["keys"]，
    config["exp_ctx"] = {"serial"}。
    """
    ctx = config.get("exp_ctx", {})
    serial = ctx.get("serial")
    keys = (config.get("sample_config") or {}).get("vmstat", {}).get("keys") or []
    if not keys:
        return []
    try:
        values = read_vmstat(serial, keys=keys)
    except RuntimeError as exc:
        # 读失败 ≠ key 全缺失：误报成后者会把权限/连接问题伪装成“设备没有这些计数器”
        print(f"  {'vmstat_keys':<28s} = 无法读取 /proc/vmstat [READ_FAILED: {exc}]", flush=True)
        return [{"param": "vmstat_keys", "expected": f"{len(keys)} 个键存在",
                 "actual": f"读取失败: {exc}", "ok": False}]
    missing = [k for k in keys if k not in values]
    print(f"  {'vmstat_keys':<28s} = {len(keys) - len(missing)}/{len(keys)} 存在 "
          f"[{'OK' if not missing else 'MISMATCH(缺 ' + str(missing) + ')'}]",
          flush=True)
    return [{"param": "vmstat_keys",
             "expected": f"{len(keys)} 个键存在",
             "actual": f"缺 {len(missing)} 个",
             "ok": not missing}]
