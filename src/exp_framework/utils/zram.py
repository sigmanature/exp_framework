"""zram 生命周期：swapoff -> reset -> algorithm/bypass -> disksize -> mkswap -> swapon。

zram 不是普通 sysctl 节点：改 disksize/算法/bypass 前必须是空设备，swap 必须先
关掉，设置完还要重新 mkswap/swapon。配置写在 config.zram。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from exp_framework import transport

RESET_MODES = ("always", "auto", "never")
_BYPASS_PATH = "/proc/sys/vm/zram_multi_pages_bypass"
_POLL_S = 0.5
_RESET_WAIT_S = 10.0


class ZramError(RuntimeError):
    """zram 配置/设置失败。"""


def _sh(serial: str, cmd: str, timeout_s: int = 30) -> str:
    return (transport.shell_root(
        serial, cmd, timeout_s=timeout_s, check=False) or "").strip()


def _read_size(serial: str, path: str) -> str:
    out = _sh(serial, f"cat {path}/disksize")
    if not out:
        raise ZramError(f"读不到 {path}/disksize")
    return out


def _read_alg(serial: str, path: str) -> str:
    raw = _sh(serial, f"cat {path}/comp_algorithm")
    if not raw:
        return ""
    for token in raw.split():
        if token.startswith("[") and token.endswith("]"):
            return token[1:-1]
    return raw.split()[0]


def _read_alg_list(serial: str, path: str) -> List[str]:
    raw = _sh(serial, f"cat {path}/comp_algorithm")
    return [token.strip("[]") for token in raw.split() if token]


def _read_bypass(serial: str) -> Optional[str]:
    out = _sh(serial, f"cat {_BYPASS_PATH}")
    return out or None


def _read_compact_threshold(serial: str, path: str) -> Optional[str]:
    out = _sh(serial, f"cat {path}/compact_threshold 2>/dev/null")
    return out or None


def _read_compact_low_threshold(serial: str, path: str) -> Optional[str]:
    out = _sh(serial, f"cat {path}/compact_low_threshold 2>/dev/null")
    return out or None


def _read_compact_delay_ms(serial: str, path: str) -> Optional[str]:
    out = _sh(serial, f"cat {path}/compact_delay_ms 2>/dev/null")
    return out or None


def _swap_active(serial: str, devpath: str) -> bool:
    return devpath in _sh(serial, "cat /proc/swaps")


def _dev_node(serial: str, dev: str) -> str:
    """设备节点路径：Android 是 /dev/block/zramN，Linux 主机是 /dev/zramN。"""
    if _sh(serial, f"test -e /dev/block/{dev} && echo yes"):
        return f"/dev/block/{dev}"
    return f"/dev/{dev}"


def _as_int(value: Any, name: str) -> int:
    try:
        n = int(str(value))
    except (TypeError, ValueError):
        raise ZramError(f"{name} 必须是整数，得到 {value!r}") from None
    if n < 0 and name == "disksize":
        raise ZramError(f"{name} 必须 >= 0（0=关闭 zram/swap），得到 {value!r}")
    return n


def _as_bypass(value: Any) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    raise ZramError(f"multi_pages_bypass 必须是 0/1 或 boolean，得到 {value!r}")


def inspect(serial: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """只读：当前 zram 状态（check/日志用）。"""
    dev = str(cfg.get("device", "zram0"))
    zpath = f"/sys/block/{dev}"
    devpath = _dev_node(serial, dev)
    return {
        "device": dev,
        "disksize": _read_size(serial, zpath),
        "comp_algorithm": _read_alg(serial, zpath),
        "multi_pages_bypass": _read_bypass(serial),
        "compact_threshold": _read_compact_threshold(serial, zpath),
        "compact_low_threshold": _read_compact_low_threshold(serial, zpath),
        "compact_delay_ms": _read_compact_delay_ms(serial, zpath),
        "swap_active": _swap_active(serial, devpath),
    }


def apply(serial: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """按 config.zram 一次性设置 zram；返回实际状态写 manifest。

    reset=always：无条件 swapoff+reset 后重设；
    reset=auto  ：目标状态与当前不一致（disksize/算法/bypass）才 reset；
    reset=never ：绝不 reset；状态不一致直接失败，只补齐 swapon。
    """
    if not isinstance(cfg, dict):
        raise ZramError(f"config.zram 必须是对象，得到 {cfg!r}")
    dev = str(cfg.get("device", "zram0"))
    zpath = f"/sys/block/{dev}"
    devpath = _dev_node(serial, dev)
    want_size = _as_int(cfg.get("disksize"), "disksize")
    want_alg = cfg.get("comp_algorithm")
    if want_alg is not None:
        want_alg = str(want_alg).strip()
        if not want_alg:
            raise ZramError("comp_algorithm 不能为空")
    want_byp = (None if "multi_pages_bypass" not in cfg
                else _as_bypass(cfg.get("multi_pages_bypass")))
    want_ct = (None if "compact_threshold" not in cfg
               else _as_int(cfg.get("compact_threshold"), "compact_threshold"))
    if want_ct is not None and not (0 <= want_ct < 100):
        raise ZramError(f"compact_threshold 必须在 0..99，得到 {want_ct}")
    want_cl = (None if "compact_low_threshold" not in cfg
               else _as_int(cfg.get("compact_low_threshold"),
                            "compact_low_threshold"))
    if want_cl is not None and not (0 <= want_cl < 100):
        raise ZramError(f"compact_low_threshold 必须在 0..99，得到 {want_cl}")
    want_cd = (None if "compact_delay_ms" not in cfg
               else _as_int(cfg.get("compact_delay_ms"), "compact_delay_ms"))
    if want_cd is not None and not (0 <= want_cd <= 60000):
        raise ZramError(f"compact_delay_ms 必须在 0..60000，得到 {want_cd}")
    mode = str(cfg.get("reset", "auto"))
    if mode not in RESET_MODES:
        raise ZramError(f"reset 必须是 {RESET_MODES}，得到 {mode!r}")
    prio = _as_int(cfg.get("swap_priority", 100), "swap_priority")

    cur_size = _read_size(serial, zpath)
    cur_alg = _read_alg(serial, zpath)
    cur_byp = _read_bypass(serial) if want_byp is not None else None
    cur_ct = _read_compact_threshold(serial, zpath) if want_ct is not None else None
    if want_ct is not None and cur_ct is None:
        raise ZramError(f"内核没有 {zpath}/compact_threshold 节点，"
                        f"无法设置 compact_threshold")
    cur_cl = (_read_compact_low_threshold(serial, zpath)
              if want_cl is not None else None)
    if want_cl is not None and cur_cl is None:
        raise ZramError(f"内核没有 {zpath}/compact_low_threshold 节点，"
                        f"无法设置 compact_low_threshold")
    cur_cd = _read_compact_delay_ms(serial, zpath) if want_cd is not None else None
    if want_cd is not None and cur_cd is None:
        raise ZramError(f"内核没有 {zpath}/compact_delay_ms 节点，"
                        f"无法设置 compact_delay_ms")
    active = _swap_active(serial, devpath)
    print(f"[zram] {dev} before: disksize={cur_size} alg={cur_alg!r} "
          f"bypass={cur_byp!r} low={cur_cl!r} delay_ms={cur_cd!r} "
          f"swap={'yes' if active else 'no'}",
          flush=True)

    # disksize=0：关闭 zram/swap（不做 mkswap/swapon，也不需要算法/bypass）
    if want_size == 0:
        if want_alg is not None or want_byp is not None:
            raise ZramError(
                "disksize=0（关闭 zram）时不能同时设置 comp_algorithm / "
                "multi_pages_bypass")
        if mode == "never" and (active or cur_size != "0"):
            raise ZramError(
                "reset=never 但 zram 仍在使用（swap="
                f"{'yes' if active else 'no'}, disksize={cur_size}），无法关闭")
        did_reset = False
        if active:
            _sh(serial, f"swapoff {devpath}", timeout_s=180)
            if _swap_active(serial, devpath):
                raise ZramError(f"swapoff {devpath} 后仍出现在 /proc/swaps")
        if cur_size != "0":
            _sh(serial, "echo 1 > " + zpath + "/reset")
            deadline = time.monotonic() + _RESET_WAIT_S
            while time.monotonic() < deadline:
                if _read_size(serial, zpath) == "0":
                    break
                time.sleep(_POLL_S)
            else:
                raise ZramError(f"reset 后 {zpath}/disksize 不为 0: "
                                f"{_read_size(serial, zpath)!r}")
            did_reset = True
        state = inspect(serial, cfg)
        if state["disksize"] != "0":
            raise ZramError(
                f"zram 关闭后 disksize 应为 0，实际 {state['disksize']!r}")
        if state["swap_active"]:
            raise ZramError(f"zram 关闭后 {devpath} 仍在 /proc/swaps")
        print(f"[zram] {dev} after: disksize=0 swap=no (off, reset={did_reset})",
              flush=True)
        return {"reset": did_reset, **state}

    # 破坏性 reset 之前先做可行性检查，避免 swapoff 之后才发现算法/节点不可用。
    if want_alg is not None:
        avail_algs = _read_alg_list(serial, zpath)
        if want_alg not in avail_algs:
            raise ZramError(
                f"comp_algorithm {want_alg!r} 不在可用列表 {avail_algs} 中")
    if want_byp is not None and cur_byp is None:
        raise ZramError(
            f"内核没有 {_BYPASS_PATH}，无法设置 multi_pages_bypass")

    reasons = []
    if cur_size != str(want_size):
        reasons.append(f"disksize {cur_size}->{want_size}")
    if want_alg is not None and cur_alg != want_alg:
        reasons.append(f"alg {cur_alg!r}->{want_alg!r}")
    if want_byp is not None and cur_byp != str(want_byp):
        reasons.append(f"bypass {cur_byp!r}->{want_byp}")
    if want_ct is not None and cur_ct != str(want_ct):
        reasons.append(f"compact_threshold {cur_ct!r}->{want_ct}")
    if want_cl is not None and cur_cl != str(want_cl):
        reasons.append(f"compact_low_threshold {cur_cl!r}->{want_cl}")
    need_reset = mode == "always" or bool(reasons)
    if mode == "never" and reasons:
        raise ZramError(
            "reset=never 但 zram 状态不一致，拒绝原地改: " + "; ".join(reasons))

    did_reset = False
    if need_reset:
        if active:
            _sh(serial, f"swapoff {devpath}", timeout_s=180)
            if _swap_active(serial, devpath):
                raise ZramError(f"swapoff {devpath} 后仍出现在 /proc/swaps")
        _sh(serial, "echo 1 > " + zpath + "/reset")
        deadline = time.monotonic() + _RESET_WAIT_S
        while time.monotonic() < deadline:
            if _read_size(serial, zpath) == "0":
                break
            time.sleep(_POLL_S)
        else:
            raise ZramError(f"reset 后 {zpath}/disksize 不为 0: "
                            f"{_read_size(serial, zpath)!r}")

        # 顺序不能反：disksize 一旦写入，init_done() 置位，
        # comp_algorithm_store() 会返回 -EBUSY。算法必须在 disksize 之前。
        if want_alg is not None:
            _sh(serial, f"echo {want_alg} > {zpath}/comp_algorithm")
            got_alg = _read_alg(serial, zpath)
            if got_alg != want_alg:
                raise ZramError(
                    f"写 comp_algorithm 失败: {got_alg!r} != {want_alg!r}")

        if want_byp is not None:
            _sh(serial, f"echo {want_byp} > {_BYPASS_PATH}")
            got_byp = _read_bypass(serial)
            if got_byp != str(want_byp):
                raise ZramError(
                    f"写 multi_pages_bypass 失败: {got_byp!r} != {want_byp}")

        if want_ct is not None:
            _sh(serial, f"echo {want_ct} > {zpath}/compact_threshold")
            got_ct = _read_compact_threshold(serial, zpath)
            if got_ct != str(want_ct):
                raise ZramError(
                    f"写 compact_threshold 失败: {got_ct!r} != {want_ct}")

        if want_cl is not None:
            _sh(serial, f"echo {want_cl} > {zpath}/compact_low_threshold")
            got_cl = _read_compact_low_threshold(serial, zpath)
            if got_cl != str(want_cl):
                raise ZramError(
                    f"写 compact_low_threshold 失败: {got_cl!r} != {want_cl}")

        _sh(serial, f"echo {want_size} > {zpath}/disksize")
        got_size = _read_size(serial, zpath)
        if got_size != str(want_size):
            raise ZramError(
                f"写 disksize 失败: {got_size!r} != {want_size}")

        did_reset = True
        print(f"[zram] {dev} reset: " + "; ".join(reasons or ["always"]),
              flush=True)

    if want_cd is not None:
        got_cd = _read_compact_delay_ms(serial, zpath)
        if got_cd != str(want_cd):
            _sh(serial, f"echo {want_cd} > {zpath}/compact_delay_ms")
            got_cd = _read_compact_delay_ms(serial, zpath)
            if got_cd != str(want_cd):
                raise ZramError(
                    f"写 compact_delay_ms 失败: {got_cd!r} != {want_cd}")

    active = _swap_active(serial, devpath)
    if not active:
        _sh(serial, f"mkswap {devpath}", timeout_s=60)
        _sh(serial, f"swapon -p {prio} {devpath}", timeout_s=60)
        if not _swap_active(serial, devpath):
            raise ZramError(f"swapon {devpath} 失败（/proc/swaps 中不存在）")

    state = inspect(serial, cfg)
    if state["disksize"] != str(want_size):
        raise ZramError(
            f"zram 最终 disksize 不符: {state['disksize']!r} != {want_size}")
    if want_alg is not None and state["comp_algorithm"] != want_alg:
        raise ZramError(
            f"zram 最终 comp_algorithm 不符: "
            f"{state['comp_algorithm']!r} != {want_alg!r}")
    if want_byp is not None and state["multi_pages_bypass"] != str(want_byp):
        raise ZramError(
            f"zram 最终 bypass 不符: "
            f"{state['multi_pages_bypass']!r} != {want_byp}")
    if want_ct is not None and state["compact_threshold"] != str(want_ct):
        raise ZramError(
            f"zram 最终 compact_threshold 不符: "
            f"{state['compact_threshold']!r} != {want_ct}")
    if want_cl is not None and state["compact_low_threshold"] != str(want_cl):
        raise ZramError(
            f"zram 最终 compact_low_threshold 不符: "
            f"{state['compact_low_threshold']!r} != {want_cl}")
    if want_cd is not None and state["compact_delay_ms"] != str(want_cd):
        raise ZramError(
            f"zram 最终 compact_delay_ms 不符: "
            f"{state['compact_delay_ms']!r} != {want_cd}")
    if not state["swap_active"]:
        raise ZramError("zram 最终未处于 swapon 状态")
    print(f"[zram] {dev} after: disksize={state['disksize']} "
          f"alg={state['comp_algorithm']!r} "
          f"bypass={state['multi_pages_bypass']!r} "
          f"delay_ms={state['compact_delay_ms']!r} swap=yes "
          f"reset={did_reset}", flush=True)
    return {"reset": did_reset, **state}
