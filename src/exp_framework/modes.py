"""expf 的前台模式：run（入队并前台跟随完整实验）与“不跑实验”的 validate / check / apply / sample / manifest check。

设计理念：**越透明越好，禁止静默**——成功项也逐条打印，失败项给出期望/实际。

  validate  离线形状校验，不连设备、不入队。打印这份配置“实际会做什么”。
  check     设备**只读**检查：读回 sysctl_nodes / boot_params 的当前值并比较，
            检查所列采样器的前置条件。永不写节点、永不刷机。
  apply     写 vendor_hooks / zram / sysctl_nodes 并回读，然后什么都不跑。不入队——它本质不是实验；
            但会改设备状态，所以设备上有 running 的实验就拒绝（没有 --force）。
            --boot-params 才会执行配置里的 boot_params 处理逻辑（由平台决定：pixel 会
            重打包/刷机/重启，自举平台只读 cmdline）。顺序：先 boot_params 后节点。
  sample    只启动采样器：走队列（占用设备要互斥）+ idle 后端，前台跟随日志，
            Ctrl-C = cancel，等采样器停止并落盘后打印产物目录。
  sampling  查看 / 切换配置的采样模式（full / light / off），只改配置文件，不连设备、不入队。
  run       入队并前台跟随一个**完整实验**：设备忙就排在后面（打印前面还有几个），日志实时转到前台，
            同时一直保存在 run_dir/runner.log（前台只是 tail，关掉终端不影响实验）。
            Ctrl-C 阶梯：第 1 次只提示 / 第 2 次取消本实验 / 第 3 次清空**本设备**全部实验
            （= expf clear --platform P --serial S）/ 第 4 次放弃等待；1 秒内的连按算一次。
            退出码：done 0 / failed 1 / 被取消或放弃等待 130 / 配置无效 2。
  manifest check  校验采样器/后端包的清单。

退出码：0 全部 OK / 1 有不一致或失败 / 2 配置无效或无法执行。
"""
from __future__ import annotations

import contextlib
import copy
import json
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

TERMINAL = ("done", "failed", "stopped", "cleanup_failed")


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def load_and_validate(path: str, serial: Optional[str] = None,
                      infer: bool = True) -> Tuple[Optional[Dict[str, Any]], int]:
    """读取并校验配置；失败打印原因并返回 (None, 2)。

    infer=True（在线命令）时先用 `adb devices -l` 的 product 推断平台：
    配置没写平台就补上，写了但与设备不一致就拒绝。离线 `validate` 传 False。
    """
    from exp_framework.experiment.validation import ConfigError, validate_config
    from exp_framework.utils.xdg import ConfigNotFound, resolve_config
    try:
        path = str(resolve_config(path))
        cfg = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except ConfigNotFound as exc:
        _err(str(exc))
        return None, 2
    except (OSError, json.JSONDecodeError) as exc:
        _err(f"读取配置失败 {path}: {exc}")
        return None, 2
    if infer:
        from exp_framework.device_platform import apply_device_platform
        target = serial or ((cfg.get("config") or {}).get("exp_ctx") or {}).get("serial")
        if target:
            err = apply_device_platform(cfg, target)
            if err:
                _err(f"配置与设备平台不匹配: {err}")
                return None, 2
    try:
        validate_config(cfg)
    except ConfigError as exc:
        _err(f"配置无效: {exc}")
        return None, 2
    return cfg, 0


# ============================================================ validate

def _brief(v: Any) -> str:
    if isinstance(v, list):
        return f"<{len(v)}项>"
    if isinstance(v, dict):
        return f"<{len(v)}键>"
    return repr(v)


def _platform_defaults_note(pname: str, pcfg: Dict[str, Any]) -> str:
    """没写、由平台声明补上的默认值（让“实际会怎样”完整可见）。"""
    import exp_framework.platform  # noqa: F401
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    defaults = {k: v for k, v in PLATFORM_REGISTRY[pname].param_defaults().items() if k not in pcfg}
    if not defaults:
        return ""
    return "  默认: {" + ", ".join(f"{k}={_brief(v)}" for k, v in defaults.items()) + "}"


def _transport_lines(cfg: Dict[str, Any], pname: str) -> List[str]:
    """传输（怎么到达设备侧）与目标系统：写明来自配置还是平台默认，没写由声明补上的默认值也列出来。"""
    import exp_framework.platform  # noqa: F401
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    from exp_framework.transport import TRANSPORT_REGISTRY, transport_from_config
    tname, settings = transport_from_config(cfg)
    explicit = isinstance((cfg.get("config") or {}).get("transport"), dict)
    cls = TRANSPORT_REGISTRY[tname]
    defaults = {k: v for k, v in cls.param_defaults().items() if k not in settings}
    line = (f"传输: {tname}（{'config.transport' if explicit else f'平台 {pname} 默认'}）  "
            f"设置: {{{', '.join(f'{k}={_brief(v)}' for k, v in settings.items())}}}")
    if defaults:
        line += "  默认: {" + ", ".join(f"{k}={_brief(v)}" for k, v in defaults.items()) + "}"
    plat = PLATFORM_REGISTRY[pname]
    return [line + f"  设备侧暂存目录: {cls.scratch_dir}",
            f"目标系统: {getattr(plat, 'target_os', 'android')}（平台 {pname} 声明；支持的传输 {list(getattr(plat, 'transports', ('adb',)))}）"]


def describe(cfg: Dict[str, Any]) -> List[str]:
    """配置“实际会做什么”的逐行描述（validate 打印）。"""
    from exp_framework.experiment import patches, privilege
    from exp_framework.experiment.config import (backend_from_config,
                                                 platform_from_config,
                                                 resolve_precondition_mode,
                                                 resolve_rounds)
    name, bcfg, glob = backend_from_config(cfg)
    pname, pcfg = platform_from_config(cfg)
    lines = [f"后端: {name}  参数: {{{', '.join(f'{k}={_brief(v)}' for k, v in bcfg.items())}}}",
             f"平台: {pname}  设置: {{{', '.join(f'{k}={_brief(v)}' for k, v in pcfg.items())}}}"
             + _platform_defaults_note(pname, pcfg),
             *_transport_lines(cfg, pname),
             privilege.explain_line(privilege.needs_root(cfg)),
             f"rounds: {resolve_rounds(glob)}  precondition: {resolve_precondition_mode(glob) or '无'}",
             f"sysctl_nodes: {len(glob.get('sysctl_nodes') or [])} 项  "
             f"boot_params: {len(glob.get('boot_params') or [])} 项"]
    refs = patches.references(glob)
    if refs:
        by: Dict[str, List[str]] = {}
        for p, who in refs:
            by.setdefault(p, []).append(who)
        lines.append(f"补丁: {len(by)} 个（运行时快照进运行目录并记 sha256）")
        for p, who in by.items():
            found = patches.resolve(p)
            lines.append(f"  {p}  " + (f"找到 {found}" if found else "⚠ 现在找不到（运行时也会找不到，结果里只有路径）")
                         + f"  ← {'、'.join(who)}")
    if glob.get("vendor_hooks"):
        lines.append("vendor_hooks: {" + ", ".join(
            f"{m}={(it or {}).get('state', 'loaded')}"
            + (f"+{len((it or {}).get('params') or {})}参数" if (it or {}).get("params") else "")
            for m, it in glob["vendor_hooks"].items()) + "}")
    if glob.get("zram"):
        lines.append("zram: {" + ", ".join(
            f"{k}={_brief(v)}" for k, v in glob["zram"].items()) + "}")
    lines += sampling_lines(cfg)
    return lines


def sampling_lines(cfg: Dict[str, Any]) -> List[str]:
    """采样部分逐行描述（validate / expf sampling 共用，保证两处说法一致）。"""
    from exp_framework.experiment.config import resolve_sample_config
    merged = resolve_sample_config(cfg.get("sample_config"))
    mode = merged.get("mode", "full")
    if mode == "off":
        return ["采样模式: off（不采样；工作负载照跑）"]
    head = ("采样模式: light（只保留轻量采样器；vmstat 固定保留）" if mode == "light"
            else "采样模式: full（按配置启用列出的全部采样器）")
    on = [(k, v) for k, v in merged.items()
          if isinstance(v, dict) and k != "cycle_sample" and v.get("enabled")]
    off = [k for k, v in merged.items()
           if isinstance(v, dict) and k != "cycle_sample" and not v.get("enabled")]
    lines = [head,
             f"采样器 启用 {len(on)}（周期引擎默认间隔 {merged['cycle_sample'].get('interval_s')}s）:"]
    for k, v in on:
        params = ", ".join(f"{pk}={_brief(pv)}" for pk, pv in v.items() if pk != "enabled")
        lines.append(f"  + {k}" + (f"  {params}" if params else ""))
    if merged.get("light_added"):
        lines.append(f"  （light 模式自动加入: {', '.join(merged['light_added'])}）")
    lines.append(f"采样器 未启用 {len(off)}: {', '.join(off) or '无'}")
    return lines


def run_validate(path: str) -> int:
    cfg, rc = load_and_validate(path, infer=False)
    if cfg is None:
        return rc
    print(f"OK  {path}（config_version {cfg['config_version']}，形状校验通过；未连设备、未入队）")
    for line in describe(cfg):
        print("  " + line)
    return 0


# ============================================================ sampling（离线切模式）

SAMPLE_MODE_ALIASES = {"on": "full", "full": "full", "light": "light", "off": "off"}


def _sampling_block(cfg: Dict[str, Any]) -> Dict[str, Any]:
    sc = cfg.get("sample_config")
    return sc if isinstance(sc, dict) else {}


def _write_config_atomic(path: Path, cfg: Dict[str, Any]) -> None:
    """按仓库模板格式原子写出配置（2 空格缩进、中文不转义、结尾换行）。"""
    import os
    import tempfile
    text = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run_sampling(path: str, mode: Optional[str] = None, dry_run: bool = False) -> int:
    """查看 / 切换配置的采样模式（离线改配置，不连设备、不入队）。

    mode=None 时只打印当前模式和它会采什么；否则把 sample_config.mode 写成
    full / light / off（on = full），校验通过后原地原子写出。只动 mode 一个键，
    采样器的键与参数全部保留——切回 full 即可恢复，不会丢配置。
    """
    from exp_framework.experiment.config import sample_mode_of
    from exp_framework.experiment.validation import ConfigError, validate_config
    src = Path(path)
    try:
        raw = json.loads(src.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        _err(f"读取配置失败 {path}: {exc}")
        return 2
    if not isinstance(raw, dict):
        _err(f"{path}: 顶层必须是 JSON 对象")
        return 2
    # 命令只改采样；但配置本身坏了就没有可靠基线，先修好再切。
    try:
        validate_config(raw)
    except ConfigError as exc:
        _err(f"当前配置不合法，先修好再切采样模式:\n{exc}")
        return 2

    effective = sample_mode_of(raw.get("sample_config"))
    if mode is None:
        sc = _sampling_block(raw)
        source = ("来自 sample_config.enabled=false" if sc.get("enabled") is False
                  else "未写 mode，缺省 full" if "mode" not in sc else f"mode={sc['mode']}")
        print(f"{path}: 采样模式 {effective}（{source}）")
        for ln in sampling_lines(raw):
            print("  " + ln)
        return 0

    target = SAMPLE_MODE_ALIASES.get(mode)
    if target is None:
        _err(f"未知采样模式 {mode!r}；可选 full / light / off（on = full）")
        return 2

    new = copy.deepcopy(raw)
    sc = _sampling_block(new)
    changed: List[str] = []
    # 没写 mode 且没有老开关时，缺省就是 full——不必为了 "on" 多写一个键。
    mode_already = (sc.get("mode") == target
                    or ("mode" not in sc and target == "full" and sc.get("enabled") is not False))
    if not mode_already:
        sc["mode"] = target
        changed.append(f"采样模式: {effective} -> {target}")
    if "enabled" in sc:
        # 老的 hard switch 与 mode 同时存在时 enabled:false 会盖住 mode，切换时必须清掉。
        sc.pop("enabled")
        changed.append("删除 sample_config.enabled（更早的总开关，会和 mode 打架；值已由 mode 表达）")
    new["sample_config"] = sc
    try:
        validate_config(new)
    except ConfigError as exc:
        _err(f"切到 {target} 之后的配置不合法，未写出:\n{exc}")
        return 2

    if not changed:
        print(f"已经是 {target}，没有改动。")
        for ln in sampling_lines(new):
            print("  " + ln)
        return 0
    if not dry_run:
        _write_config_atomic(src, new)
    print(("预览（未写出）: " if dry_run else f"已写入 {src}: ") + "; ".join(changed))
    for ln in sampling_lines(new):
        print("  " + ln)
    if not dry_run:
        print("提示: 已在运行 / 已入队的实验使用入队时的配置快照，不受这次改动影响；下一次 enqueue 才用新值。")
    return 0


# ============================================================ 设备公共

def _serial_of(cfg: Dict[str, Any], serial: Optional[str]) -> Optional[str]:
    return serial or (cfg["config"].get("exp_ctx") or {}).get("serial")


def running_runs(platform: str, serial: str) -> List[Dict[str, Any]]:
    from exp_framework.utils.exp_lock import exp_lock_get
    entry = exp_lock_get(platform, serial) or {}
    return [r for r in entry.get("runs", []) if r.get("state") == "running"]


def _privilege(cfg: Dict[str, Any], serial: str) -> Optional[str]:
    """按配置创建并绑定传输（缺省取平台默认），再探测并绑定权限模式；失败返回原因文案。"""
    from exp_framework import transport
    from exp_framework.experiment import privilege
    try:
        transport.setup(cfg, serial)
        why = transport.ensure_privilege_if_possible(serial)
    except RuntimeError as exc:
        return str(exc)
    if why is None:
        return None
    # check / apply 的语义：apply 永远要写；check 只读，配置里没有需要 root 的东西就允许无特权地读
    reasons = privilege.needs_root(cfg)
    return privilege.refusal(reasons, serial, why) if reasons else None


def _with_serial(cfg: Dict[str, Any], serial: str) -> Dict[str, Any]:
    glob = {k: v for k, v in cfg["config"].items() if k not in ("backend", "platform", "transport")}
    glob = copy.deepcopy(glob)
    glob.setdefault("exp_ctx", {})["serial"] = serial
    return glob


def _make_platform(cfg: Dict[str, Any], serial: str, glob: Dict[str, Any]):
    import exp_framework.platform  # noqa: F401
    from exp_framework.experiment.config import platform_from_config
    from exp_framework.experiment.platform import create_platform
    name, pcfg = platform_from_config(cfg)
    return create_platform(name, pcfg, glob, serial,
                           Path("/tmp") / f"expf_mode_{serial.replace(':', '_')}",
                           threading.Event())


def _print_results(title: str, results: Sequence[Dict[str, Any]]) -> Tuple[int, int]:
    ok = sum(1 for r in results if r["ok"])
    print(f"{title}: {ok}/{len(results)} OK")
    return ok, len(results)


# ============================================================ check

def run_check(path: str, serial: Optional[str]) -> int:
    cfg, rc = load_and_validate(path, serial)
    if cfg is None:
        return rc
    serial = _serial_of(cfg, serial)
    if not serial:
        _err("缺少设备：用 --serial 指定，或在配置 exp_ctx.serial 里写")
        return 2
    from exp_framework.experiment.config import platform_from_config
    from exp_framework.utils import sysctl_util
    pname, _ = platform_from_config(cfg)
    why = _privilege(cfg, serial)
    if why:
        _err(f"无法在 {serial} 上取得 root 权限，只读检查也需要读 root 才能读的节点: {why}")
        return 2
    print(f"check  {path}  设备 {serial}  平台 {pname}（只读：不写节点、不刷机）")
    busy = running_runs(pname, serial)
    if busy:
        print(f"  注意: 设备上有 running 的实验 {[r['exp_id'] for r in busy]}；"
              f"本命令只读，不会干扰，但读到的是实验进行中的状态")
    glob = _with_serial(cfg, serial)
    bad = total = 0

    nodes = glob.get("sysctl_nodes") or []
    print(f"\n[sysctl_nodes] {len(nodes)} 项")
    if nodes:
        ok, n = _print_results("  汇总", sysctl_util.check(glob))
        bad, total = bad + n - ok, total + n

    hooks = glob.get("vendor_hooks") or {}
    if hooks:
        from exp_framework.utils import vendor_hook
        print(f"\n[vendor_hooks] {len(hooks)} 个模块（只读：不加载、不卸载、不写参数）")
        try:
            ok, n = _print_results("  汇总", vendor_hook.check(serial, hooks))
            bad, total = bad + n - ok, total + n
        except Exception as exc:
            _err(f"  vendor_hooks 读取失败: {exc}")
            bad, total = bad + 1, total + 1

    zcfg = glob.get("zram")
    if zcfg:
        print("\n[zram]")
        try:
            from exp_framework.utils import zram as zram_util
            st = zram_util.inspect(serial, zcfg)
            checks = [
                ("disksize", str(int(zcfg["disksize"])), st["disksize"]),
                ("swap", "yes", "yes" if st["swap_active"] else "no"),
            ]
            if zcfg.get("comp_algorithm") is not None:
                checks.append(("comp_algorithm", str(zcfg["comp_algorithm"]),
                               st["comp_algorithm"]))
            if "multi_pages_bypass" in zcfg:
                want = zcfg["multi_pages_bypass"]
                want = ("1" if want else "0") if isinstance(want, bool) else str(want)
                checks.append(("multi_pages_bypass", want,
                               st["multi_pages_bypass"] or ""))
            for name, want, got in checks:
                ok = want == got
                print(f"  {name:<24s} = {got!r:<30s} "
                      f"[{'OK' if ok else 'DIFF(期望=' + want + ')'}]")
                total += 1
                if not ok:
                    bad += 1
        except Exception as exc:
            _err(f"  zram 读取失败: {exc}")
            total += 1
            bad += 1

    bp = glob.get("boot_params") or []
    print(f"\n[boot_params] {len(bp)} 项")
    if bp:
        platform = _make_platform(cfg, serial, glob)
        ok, n = _print_results("  汇总", platform.check_boot_params(bp))
        bad, total = bad + n - ok, total + n

    b, t = _check_backend(cfg, serial)
    bad, total = bad + b, total + t

    b, t = _check_samplers(cfg, serial)
    bad, total = bad + b, total + t
    print(f"\n总计: {total - bad}/{total} OK，{bad} 项不一致/缺失")
    return 0 if bad == 0 else 1


def _check_backend(cfg: Dict[str, Any], serial: str) -> Tuple[int, int]:
    """后端要启动的包是否都已安装（只读）。后端没有 packages 就跳过。返回 (不通过数, 检查数)。"""
    from exp_framework.utils import pkg_utils
    print("\n[后端]")
    rows = pkg_utils.verify({"exp_ctx": {"serial": serial}, "config": cfg["config"]})
    if not rows:
        print("  （后端没有 packages，无需检查）")
    return sum(1 for r in rows if not r["ok"]), len(rows)


def _check_samplers(cfg: Dict[str, Any], serial: str) -> Tuple[int, int]:
    """所列采样器的设备端前置条件（只读）。返回 (不通过数, 检查数)。

    复用各工具模块已有的只读预检 verify(config)（vmstat keys / tasktime 进程 /
    trace 事件+stacktrace+filter），它们读合并后的 sample_config；这里只传**已启用**
    的段（verify 不看 enabled，传未启用的段会检查没人要的东西）。
    """
    from exp_framework.experiment.config import resolve_sample_config
    from exp_framework.utils import tasktime_utils, trace_utils, vmstat_utils
    merged = resolve_sample_config(cfg.get("sample_config"))
    print("\n[采样器前置条件]")
    if not merged["enabled"]:
        print("  总开关关闭，跳过")
        return 0, 0
    listed = {k: v for k, v in merged.items()
              if isinstance(v, dict) and k != "cycle_sample" and v.get("enabled")}
    probe_cfg = {"exp_ctx": {"serial": serial}, "sample_config": listed}
    rows: List[Dict[str, Any]] = []
    for name, fn in (("vmstat", vmstat_utils.verify), ("tasktime", tasktime_utils.verify),
                     ("trace", trace_utils.verify)):
        if name in listed:
            rows += fn(probe_cfg)
    unchecked = sorted(set(listed) - {"vmstat", "tasktime", "trace"})
    if unchecked:
        print(f"  无设备端预检（跳过）: {', '.join(unchecked)}")
    if not rows:
        print("  （所列采样器没有可预检的设备端前置条件）")
    bad = sum(1 for r in rows if not r["ok"])
    return bad, len(rows)


# ============================================================ apply

def run_apply(path: str, serial: Optional[str], boot_params: bool = False) -> int:
    cfg, rc = load_and_validate(path, serial)
    if cfg is None:
        return rc
    serial = _serial_of(cfg, serial)
    if not serial:
        _err("缺少设备：用 --serial 指定，或在配置 exp_ctx.serial 里写")
        return 2
    from exp_framework.experiment.config import platform_from_config
    from exp_framework.utils import sysctl_util
    pname, _ = platform_from_config(cfg)
    busy = running_runs(pname, serial)
    if busy:
        _err(f"拒绝 apply：设备 {serial} 上有 running 的实验 {[r['exp_id'] for r in busy]}。"
             f"写节点会污染它的变量；等它结束或先 `expf cancel`。")
        return 1
    why = _privilege(cfg, serial)
    if why:
        _err(f"无法在 {serial} 上取得 root 权限，不能写节点: {why}")
        return 2
    glob = _with_serial(cfg, serial)
    nodes = glob.get("sysctl_nodes") or []
    bp = glob.get("boot_params") or []
    zcfg = glob.get("zram")
    hooks = glob.get("vendor_hooks") or {}
    print(f"apply  {path}  设备 {serial}  平台 {pname}")
    print(f"  将处理: boot_params {len(bp)} 项（{'执行' if boot_params else '不处理，加 --boot-params 才执行'}）；"
          f"vendor_hooks {len(hooks)} 个模块；zram {'1 块' if zcfg else '无'}；sysctl_nodes {len(nodes)} 项（写入并回读）")
    bad = total = 0
    if boot_params and bp:
        print("\n[boot_params]（由平台决定怎么处理；pixel 不匹配会重打包/刷机/重启）")
        platform = _make_platform(cfg, serial, glob)
        ok, n = _print_results("  汇总", platform.apply_boot_params(bp))
        bad, total = bad + n - ok, total + n
    if hooks:
        from exp_framework.utils import vendor_hook
        print(f"\n[vendor_hooks] {len(hooks)} 个模块：调状态 → 写参数 → 回读（不还原）")
        try:
            ok, n = _print_results("  汇总", vendor_hook.apply(serial, hooks))
            bad, total = bad + n - ok, total + n
        except Exception as exc:
            _err(f"  vendor_hooks 设置失败: {exc}")
            bad, total = bad + 1, total + 1
    if zcfg:
        print("\n[zram] swapoff/reset/disksize/bypass/mkswap/swapon")
        try:
            from exp_framework.utils import zram as zram_util
            st = zram_util.apply(serial, zcfg)
            print(f"  {st['device']}: disksize={st['disksize']} "
                  f"alg={st['comp_algorithm']!r} "
                  f"bypass={st['multi_pages_bypass']!r} "
                  f"swap={st['swap_active']} reset={st['reset']}")
            total += 1
        except Exception as exc:
            _err(f"  zram 设置失败: {exc}")
            bad += 1
            total += 1
    print(f"\n[sysctl_nodes] 写入并回读 {len(nodes)} 项")
    if nodes:
        ok, n = _print_results("  汇总", sysctl_util.apply(glob))
        bad, total = bad + n - ok, total + n
    print(f"\n总计: {total - bad}/{total} OK，{bad} 项不一致")
    return 0 if bad == 0 else 1


# ============================================================ sample

def sample_config_for(cfg: Dict[str, Any], serial: str,
                      duration_s: Optional[float]) -> Dict[str, Any]:
    """把一份配置变成“只采样”：后端换 idle，剥掉一切会改变设备状态的东西。"""
    new = copy.deepcopy(cfg)
    c = new["config"]
    c["backend"] = {"name": "idle", "config": {"duration_s": duration_s} if duration_s else {}}
    for k in ("sysctl_nodes", "boot_params", "precondition", "platform",
              "rounds", "zram", "vendor_hooks"):
        c.pop(k, None)
    # 平台设置不能只剥掉：有的平台把“改设备”做成默认开（linux 每轮锁 CPU 调频），剥掉反而回到默认开。由平台自己说怎么关。
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    plat = PLATFORM_REGISTRY.get(((cfg.get("config") or {}).get("exp_ctx") or {}).get("platform"))
    quiet = plat.sample_only_settings() if plat is not None else {}
    if quiet:
        c["platform"] = dict(quiet)
    ctx = c.setdefault("exp_ctx", {})
    ctx["serial"] = serial
    ctx["exp_name"] = f"sample_{serial.replace(':', '_')}"
    return new


def _find_run(exp_id: str) -> Optional[Dict[str, Any]]:
    from exp_framework.queue_control import find_runs
    rows = find_runs(exp_id)
    return rows[0] if rows else None


def run_sample(path: str, serial: Optional[str], duration_s: Optional[float],
               poll_s: float = 1.0, _sleep=time.sleep) -> int:
    cfg, rc = load_and_validate(path, serial)
    if cfg is None:
        return rc
    serial = _serial_of(cfg, serial)
    if not serial:
        _err("缺少设备：用 --serial 指定，或在配置 exp_ctx.serial 里写")
        return 2
    from exp_framework.cli import enqueue_config
    from exp_framework.experiment.config import resolve_sample_config
    from exp_framework.experiment.validation import ConfigError, validate_config
    new = sample_config_for(cfg, serial, duration_s)
    merged = resolve_sample_config(new.get("sample_config"))
    listed = [k for k, v in merged.items()
              if isinstance(v, dict) and k != "cycle_sample" and v.get("enabled")]
    if not merged["enabled"] or not listed:
        _err("这份配置没有启用任何采样器（sample_config 为空或总开关关闭），没有可采样的东西")
        return 2
    try:
        validate_config(new)
    except ConfigError as exc:
        _err(f"派生出的采样配置无效: {exc}")
        return 2
    print(f"sample  采样器 {', '.join(listed)}  设备 {serial}  "
          f"{'持续 %ss' % duration_s if duration_s else '直到 Ctrl-C'}")
    print("  已剥离: sysctl_nodes / boot_params / precondition / platform 设置 / rounds / zram / vendor_hooks；后端 = idle")
    rc, exp_id, run_dir = enqueue_config(new, serial, agent_tool="expf-sample")
    if rc != 0:
        return rc
    return follow_run(exp_id, run_dir, poll_s=poll_s, _sleep=_sleep)


# 前台 Ctrl-C 的阶梯。动作名：hint 只提示 / cancel 取消本实验 / clear 清空本设备全部实验 /
# abandon 不再等待（退出前台，实验由调度器和 runner 继续收尾）。最后一级重复生效。
RUN_STAGES = ("hint", "cancel", "clear", "abandon")      # expf run
SAMPLE_STAGES = ("cancel", "abandon")                    # expf sample（保持原行为）


class InterruptLadder:
    """Ctrl-C 按第几下对应什么动作。纯逻辑（时钟可注入），不碰队列和终端。

    debounce_s：与上一次**被计数**的按键间隔小于它的按键算同一次、返回 "ignore"。
    runner 收到取消后要收尾几十秒，这期间看着没动静很容易连按；不防抖的话，几下乱按就会
    直接升级到“清空整台设备”。
    """

    def __init__(self, stages: Sequence[str], debounce_s: float = 0.0, clock=time.monotonic):
        self.stages = tuple(stages)
        self.debounce_s = debounce_s
        self._clock = clock
        self.count = 0                       # 已被计数的按键数
        self._last: Optional[float] = None

    def press(self) -> str:
        now = self._clock()
        if self._last is not None and now - self._last < self.debounce_s:
            return "ignore"
        self._last = now
        action = self.stages[min(self.count, len(self.stages) - 1)]
        self.count += 1
        return action


@contextlib.contextmanager
def _sigint_ignored():
    """执行 cancel/clear 的这一小段时忽略 SIGINT：它们是读改写 cursor 的操作，不该被下一下 Ctrl-C 从中间打断。"""
    try:
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:                       # 不在主线程（测试/嵌入）：没法改信号处置，照常执行
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)


def _device_rows(platform: str, device: str) -> List[Dict[str, Any]]:
    """该设备上 queued/running 的项（队列顺序：running 在前，其后按提交先后）。"""
    from exp_framework.utils.exp_lock import exp_lock_iter_runs
    rows = exp_lock_iter_runs(platform=platform, device=device, states=("queued", "running"))
    rows.sort(key=lambda r: (0 if r.get("state") == "running" else 1, r.get("submitted_at") or ""))
    return rows


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n} B"


def _file_summary(out: Path, max_listed: int = 30) -> List[str]:
    """产物清单。文件不多就逐个列；多了（长实验几百个）只列顶层文件和各子目录的文件数/大小，不刷屏。"""
    files = sorted(p for p in out.rglob("*") if p.is_file())
    if len(files) <= max_listed:
        return [f"  {p.relative_to(out)}  ({p.stat().st_size} B)" for p in files]
    top = [p for p in files if p.parent == out]
    lines = [f"  共 {len(files)} 个文件。顶层 {len(top)} 个:"]
    lines += [f"    {p.name}  ({p.stat().st_size} B)" for p in top[:20]]
    if len(top) > 20:
        lines.append(f"    …… 另有 {len(top) - 20} 个")
    per_dir: Dict[str, List[int]] = {}
    for p in files:
        rel = p.relative_to(out)
        if len(rel.parts) > 1:
            n_size = per_dir.setdefault(rel.parts[0], [0, 0])
            n_size[0] += 1
            n_size[1] += p.stat().st_size
    if per_dir:
        lines.append(f"  子目录 {len(per_dir)} 个:")
        for d, (n, size) in sorted(per_dir.items()):
            lines.append(f"    {d}/  {n} 个文件  {_human_size(size)}")
    return lines


INDEX_WAIT_S = 3.0      # 终态已出现但 artifacts.json 还没写好时最多等多久（runner 把它放在最后写）


def _artifact_index_line(out: Path, _sleep=time.sleep) -> str:
    """一行说明产物索引。runner 先放锁、最后才写索引，所以终态刚出现时可能还差几十毫秒——
    只在“state/outcome.json 已在、索引未到”时短等一下；等不到就明说，不装作没这回事。"""
    idx = out / "artifacts.json"
    waited = 0.0
    while not idx.exists() and (out / "state" / "outcome.json").exists() and waited < INDEX_WAIT_S:
        _sleep(0.1)
        waited += 0.1
    if not idx.exists():
        return "产物索引: 无（artifacts.json 没有生成；runner 异常退出的运行没有它，目录里的文件仍在）"
    try:
        from exp_framework.experiment import artifacts
        return f"产物索引: {idx}  ({artifacts.summary_line(json.loads(idx.read_text(encoding='utf-8')))})"
    except (OSError, ValueError, KeyError) as exc:
        return f"产物索引: {idx} 读不出来: {exc}"


def _print_final(exp_id: str, run_dir: str, state: Optional[str], row: Optional[Dict[str, Any]]) -> None:
    outcome = (row or {}).get("outcome") or {}
    print(f"\n[{exp_id}] 终态 {state}  reason={outcome.get('reason_code')}  {outcome.get('reason_detail', '')}")
    out = Path(run_dir)
    if not out.is_dir():
        return
    print(f"产物目录: {out}")
    print(f"日志: {out / 'runner.log'}")
    print(_artifact_index_line(out))
    for line in _file_summary(out):
        print(line)
    mf = out / "run_manifest.json"
    if mf.exists():
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        extra = ""
        if m.get("cleanup_errors"):
            extra = f" cleanup_errors={m['cleanup_errors']}"
        print(f"manifest: status={m.get('status')} samples={m.get('samples')} "
              f"rounds_done={m.get('rounds_done')} "
              f"rounds={[r.get('errors') for r in m.get('rounds', []) if r.get('errors')] or '无采样错误'}{extra}")


def follow_run(exp_id: str, run_dir: str, poll_s: float = 1.0, _sleep=time.sleep, *,
               stages: Sequence[str] = SAMPLE_STAGES, debounce_s: float = 0.0,
               stopped_rc: int = 0, _clock=time.monotonic) -> int:
    """前台跟随一个队列项：排队时打印状态和位置，运行时转播 runner.log，Ctrl-C 按阶梯处理，
    等到终态并打印摘要。

    日志始终由调度器拉起的 runner 写进 <run_dir>/runner.log，这里只是跟随（tail）——终端断了
    不丢日志，实验也不受影响。
    退出码：done→0，stopped→stopped_rc（run 用 130，sample 用 0），其他终态→1，放弃等待→130。
    """
    from exp_framework.queue_control import cancel, clear
    log = Path(run_dir) / "runner.log"
    pos = 0
    last_state = None
    ladder = InterruptLadder(stages, debounce_s, _clock)
    cancel_sent = False
    row: Optional[Dict[str, Any]] = None
    dev: Optional[Tuple[str, str]] = None
    last_ahead: Optional[Tuple[int, int]] = None
    delay_noted = False

    def others_on_device() -> List[Dict[str, Any]]:
        return [r for r in _device_rows(*dev) if r.get("exp_id") != exp_id] if dev else []

    def on_interrupt() -> Optional[int]:
        """返回 None 继续等待；返回整数 = 立刻以该退出码返回。"""
        nonlocal cancel_sent
        action = ladder.press()
        if action == "ignore":
            print(f"[{exp_id}] （{ladder.debounce_s:g} 秒内的连按已忽略）", flush=True)
            return None
        has_clear = "clear" in stages
        with _sigint_ignored():
            if action == "hint":
                print(f"\n[{exp_id}] 收到 Ctrl-C（第 {ladder.count} 次，仅提示，什么都没动）。\n"
                      f"    再按一次 = 取消本实验（会收尾落盘）；再按两次 = 清空设备 "
                      f"{dev[0] + ':' + dev[1] if dev else '?'} 上的全部实验。", flush=True)
            elif action == "cancel":
                res = cancel(exp_id)
                cancel_sent = True
                if has_clear:
                    others = others_on_device()
                    ids = ", ".join(r["exp_id"] for r in others[:6]) + (" …" if len(others) > 6 else "")
                    print(f"\n[{exp_id}] Ctrl-C（第 {ladder.count} 次）→ 取消本实验: {res}。正在收尾落盘…\n"
                          f"    再按一次 = 清空设备 {dev[0]}:{dev[1] if dev else '?'} 上其余 {len(others)} 个实验"
                          f"{'（' + ids + '）' if others else ''}；本实验已在收尾，不会重发信号。", flush=True)
                else:
                    print(f"\n[{exp_id}] Ctrl-C → cancel；等待采样器停止并落盘（再按一次 Ctrl-C 放弃等待）…", flush=True)
                    print(f"[{exp_id}] cancel: {res}", flush=True)
            elif action == "clear":
                if not dev:
                    print(f"\n[{exp_id}] 无法确定设备，未清空；再按一次放弃等待。", flush=True)
                else:
                    results = clear(dev[0], dev[1], skip_stopping=[exp_id] if cancel_sent else [])
                    print(f"\n[{exp_id}] Ctrl-C（第 {ladder.count} 次）→ 清空设备 {dev[0]}:{dev[1]}"
                          f"（共 {len(results)} 项）:", flush=True)
                    for r in results:
                        print(f"    {r['exp_id']} ({r['state']}): {r['action']}", flush=True)
                    print("    等待本实验收尾；再按一次 Ctrl-C 放弃等待…", flush=True)
            else:  # abandon
                print("\n再次中断：不再等待（实验仍会由调度器/runner 收尾，可用 expf list 查看）", flush=True)
                return 130
        return None

    while True:
        try:
            row = _find_run(exp_id) or row
            state = (row or {}).get("state")
            if row and row.get("platform") and row.get("device"):
                dev = (row["platform"], row["device"])
            if state != last_state:
                print(f"[{exp_id}] 状态: {state}", flush=True)
                last_state = state
            if state == "queued" and dev:
                rows = _device_rows(*dev)
                ids = [r.get("exp_id") for r in rows]
                if exp_id in ids:
                    ahead = rows[:ids.index(exp_id)]
                    key = (sum(1 for r in ahead if r.get("state") == "running"),
                           sum(1 for r in ahead if r.get("state") == "queued"))
                    if key != last_ahead:
                        last_ahead = key
                        if sum(key):
                            print(f"[{exp_id}] 排队中：前面还有 {sum(key)} 个（运行中 {key[0]} / 排队 {key[1]}）", flush=True)
                        else:
                            print(f"[{exp_id}] 排队中：队首，等待调度器拉起…", flush=True)
                if row and not delay_noted:
                    from exp_framework.utils.exp_lock import is_delayed
                    if is_delayed(row):
                        delay_noted = True
                        try:
                            from datetime import datetime
                            at = datetime.fromisoformat(str(row["not_before"]).replace("Z", "+00:00")).astimezone()
                            print(f"[{exp_id}] 延时启动：{at.strftime('%m-%d %H:%M:%S')} 之前不会开始（Ctrl-C 取消）", flush=True)
                        except (ValueError, TypeError, KeyError):
                            print(f"[{exp_id}] 延时启动：not_before={row.get('not_before')}", flush=True)
            if log.exists():
                with log.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(pos)
                    chunk = fh.read()
                    pos = fh.tell()
                if chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
            if state in TERMINAL:
                break
            _sleep(poll_s)
        except KeyboardInterrupt:
            rc = on_interrupt()
            if rc is not None:
                return rc
    _print_final(exp_id, run_dir, last_state, row)
    if last_state == "done":
        return 0
    if last_state == "stopped":
        return stopped_rc
    return 1


def run_run(path: str, serial: Optional[str], out_base: Optional[str] = None,
            exp_name: Optional[str] = None, delay: Optional[str] = None,
            poll_s: float = 1.0, _sleep=time.sleep, _clock=time.monotonic) -> int:
    """入队并前台跟随：设备忙就排在后面，日志实时转到前台并一直保存在 <run_dir>/runner.log。"""
    cfg, rc = load_and_validate(path, serial)
    if cfg is None:
        return rc
    serial = _serial_of(cfg, serial)
    if not serial:
        _err("缺少设备：用 --serial 指定，或在配置 exp_ctx.serial 里写")
        return 2
    from exp_framework.cli import enqueue_config
    rc, exp_id, run_dir = enqueue_config(cfg, serial, exp_name=exp_name, delay=delay,
                                         out_base=out_base, agent_tool="expf-run")
    if rc != 0:
        return rc
    print(f"run  前台跟随 {run_dir}/runner.log（日志一直保存在那里；关掉终端不影响实验）")
    print("  Ctrl-C：第 1 次只提示 · 第 2 次取消本实验 · 第 3 次清空本设备全部实验 · 第 4 次放弃等待"
          "（1 秒内的连按算一次）")
    return follow_run(exp_id, run_dir, poll_s, _sleep, stages=RUN_STAGES, debounce_s=1.0,
                      stopped_rc=130, _clock=_clock)


# ============================================================ manifest check

def run_manifest_check(targets: Sequence[str], kind: Optional[str]) -> int:
    """逐个检查插件并打印每一项的 OK/FAIL（成功项也打印）。覆盖两种形态：
    清单型包（目录 + sampler.json/backend.json）和 Python 插件（单文件 `*.py` 或包目录）。"""
    from exp_framework.experiment import manifest as mf
    from exp_framework.experiment import pyplugins
    old_warn, pyplugins.WARN = pyplugins.WARN, False   # 下面会逐个列出每个插件的状态，不让 import 时再打一遍
    try:
        import exp_framework.backend  # noqa: F401  (注册内置 + 标准目录里的插件，重名才查得出来)
        import exp_framework.platform  # noqa: F401
        import exp_framework.experiment.samplers  # noqa: F401
    finally:
        pyplugins.WARN = old_warn
    kinds = [kind] if kind else list(mf.KINDS)
    pkg_dirs: List[Tuple[str, Path]] = []
    py_files: List[Path] = []
    if not targets:
        for k in kinds:
            for root in mf.default_roots(k):
                if root.is_dir():
                    pkg_dirs += [(k, p) for p in sorted(root.iterdir())
                                 if p.is_dir() and (p / f"{k}.json").is_file()]
        for k in ([kind] if kind else list(pyplugins.KINDS)):
            py_files += pyplugins.plugin_files(k)
    for t in targets:
        d = Path(t)
        if d.is_file() and d.suffix == ".py":
            py_files.append(d)
            continue
        if d.is_dir() and (d / "__init__.py").is_file():
            py_files.append(d)          # 直接给一个多文件插件包
            continue
        for k in kinds:
            if (d / f"{k}.json").is_file():
                pkg_dirs.append((k, d))
            elif d.is_dir():
                pkg_dirs += [(k, p) for p in sorted(d.iterdir())
                             if p.is_dir() and (p / f"{k}.json").is_file()]
        if d.is_dir():
            py_files += pyplugins.files_in(d)
    if not pkg_dirs and not py_files:
        _err("没有找到任何插件（包目录下需有 sampler.json 或 backend.json，或是 .py 插件文件）")
        return 2
    bad = 0
    warns = 0

    def _warn_missing_desc(label: str, specs: Any) -> None:
        """参数没有 description：`expf explain` / UI 提示就没东西可显示。只警告，不影响退出码。"""
        nonlocal warns
        miss = sorted(k for k, v in (specs or {}).items() if not str((v or {}).get("description") or "").strip())
        if miss:
            warns += 1
            print(f"WARN  {label}  参数缺说明: {', '.join(miss)}（给每个参数写一句 description）")

    seen: Dict[Tuple[str, str], Path] = {}
    for k, d in pkg_dirs:
        try:
            m = mf.load_manifest(d, k)
        except mf.ManifestError as exc:
            bad += 1
            print(f"FAIL  {k}  {d}\n      {exc}")
            continue
        if (k, m.name) in seen:
            bad += 1
            print(f"FAIL  {k}  {d}\n      重名: 与 {seen[(k, m.name)]} 同名")
            continue
        seen[(k, m.name)] = d
        what = (f"source×{len(m.sources)}" if m.sources else f"entry={m.entry.name}")
        if m.params is not None:
            params = ", ".join(sorted(m.params)) or "(无)"
        else:                      # source 型没有消费者 → 拒绝任何字段；entry 型 → 透传成命令行
            params = "(无参数，写任何字段都会报错)" if m.sources else "(未声明，透传成命令行)"
        print(f"OK    {k:<8s} {m.name:<18s} runs_on={m.runs_on:<6s} {what:<14s} params: {params}")
        _warn_missing_desc(f"{k} {m.name}", m.params)
    n_py = 0
    for f in py_files:
        res = pyplugins.check(f)
        if res.error is not None:
            bad += 1
            print(f"FAIL  python   {res.path}\n      {res.error}")
            continue
        for k, name in res.registered:
            n_py += 1
            cls = pyplugins.registry(k)[name]
            specs = cls.declared_params()
            params = (", ".join(sorted(specs)) or "(无)") if specs is not None else "(未声明，不校验)"
            print(f"OK    {k:<8s} {name:<18s} python  {res.path.name:<22s} params: {params}")
            _warn_missing_desc(f"{k} {name}", specs)
    print(f"\n汇总: {len(seen) + n_py} 个有效（清单型包 {len(seen)}，Python 插件 {n_py}）, {bad} 个失败"
          + (f"，{warns} 个有警告（参数缺说明）" if warns else ""))
    return 0 if bad == 0 else 1


# ---------------------------------------------------------------- expf config（共享偏好）

def _show(v: Any) -> str:
    return "(未设置)" if v == "" or v is None else (json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v)


def _prefs():
    from exp_framework.utils import preferences
    return preferences


def run_config_list(show_origin: bool = False, as_json: bool = False) -> int:
    """列出全部偏好，并逐条说明“实际用的编辑器命令”从哪来。"""
    P = _prefs()
    try:
        vals = P.resolve()
        ed, dired = P.effective_editor(vals), P.effective_dir_editor(vals)
    except P.PreferencesError as exc:
        _err(str(exc))
        return 2
    if as_json:
        print(json.dumps({
            "file": str(P.user_file()),
            "values": {k: {"value": v.value, "origin": v.origin, "source": v.source} for k, v in vals.items()},
            "effective": {"editor": {"command": ed.template, "origin": ed.origin},
                          "dir_editor": {"command": dired.template, "origin": dired.origin}},
        }, ensure_ascii=False, indent=2))
        return 0
    width = max(len(k) for k in vals)
    for k, v in vals.items():
        line = f"{k:<{width}} = {_show(v.value)}"
        print(f"{line}    [{v.where()}]" if show_origin else line)
    print(f"\n偏好文件: {P.user_file()}{'' if P.user_file().exists() else '（还不存在，第一次 expf config set 时创建）'}")
    print(f"实际用来打开文件的命令: {ed.template}    ← {ed.origin}")
    print(f"实际用来打开目录的命令: {dired.template}    ← {dired.origin}")
    return 0


def run_config_get(key: str, show_origin: bool = False) -> int:
    P = _prefs()
    try:
        v = P.get(key)
    except P.PreferencesError as exc:
        _err(str(exc))
        return 2
    text = v.value if isinstance(v.value, str) else json.dumps(v.value)
    print(f"{text}\t[{v.where()}]" if show_origin else text)
    return 0


def run_config_set(key: str, value: str) -> int:
    P = _prefs()
    try:
        old, new, path = P.set_user(key, value)
        eff = P.get(key)
    except P.PreferencesError as exc:
        _err(str(exc))
        return 2
    print(f"{key}: {_show(old)} → {_show(new)}    已写入 {path}")
    if eff.origin in ("env", "cli"):
        print(f"注意: {eff.where()} 仍然覆盖这个值，当前生效的是 {_show(eff.value)}（取消那一层才会用到刚写的）")
    return 0


def run_config_unset(key: str) -> int:
    P = _prefs()
    try:
        old, path = P.unset_user(key)
    except P.PreferencesError as exc:
        _err(str(exc))
        return 2
    if old is None:
        print(f"{key}: 用户文件里本来就没有（{path}），什么都没改")
    else:
        print(f"{key}: 已从 {path} 删除（原值 {_show(old)}），回到更低一层的值")
    return 0


def run_config_test_open(target: Optional[str], directory: bool = False, dry_run: bool = False) -> int:
    """“测试打开”：用和 expf UI / log_view 同样的方式（非交互）打开一个文件或目录，说清楚运行了什么命令、结果如何。"""
    P = _prefs()
    line = None
    try:
        if target is None:
            if dry_run:                                   # 只演练：不写任何文件，用示意路径
                folder = Path.home() / ".cache" / "expf" / "open_test"
                path, line = (folder if directory else folder / "expf_open_test.txt"), P.OPEN_TEST_LINE
            else:
                path, line = P.open_test_target(directory)
        else:
            path_s, sep, tail = target.rpartition(":")
            if sep and tail.isdigit() and path_s and not Path(target).exists():
                path, line = Path(path_s), int(tail)
            else:
                path = Path(target)
            if not path.exists():
                _err(f"{path} 不存在")
                return 2
        if dry_run:
            vals = P.resolve()
            is_dir = path.is_dir() or (target is None and directory)
            ec = P.effective_dir_editor(vals) if is_dir else P.effective_editor(vals)
            argv = P.expand(ec.template, file=str(path), line=line, dir=str(path if is_dir else path.parent),
                            append="dir" if is_dir else "file")
            print(f"（只演练，不启动）将运行: {P.shlex.join(argv)}\n  来源: {ec.origin}")
            return 0
        res = P.open_target(str(path), line, wait_s=2.0)
    except P.PreferencesError as exc:
        _err(str(exc))
        return 2
    print(res.describe())
    return 0 if res.ok else 1