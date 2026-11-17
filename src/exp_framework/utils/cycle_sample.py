"""cycle_sample 统一只读采样（设备端单进程 + 每 probe 一个 CSV）。

设计（用户确认的最终形态）：
  - 只读样本抽象成 probe 声明：
      kind:  file(单路径) / files(模板+key) / dir(目录+key 文件)
      parse: kv / table(buddyinfo|pagetypeinfo)
  - 设备端脚本不解析：file 原样 cat；dir/files 逐 key 输出单行 "key value"。
    每 probe 一个 interval_s（缺省用 cycle_sample.interval_s，再缺省 60）。
  - 周期采样：device 循环每秒 tick，到点把各 probe 原始输出追加到
    raw/<name>.log（同一 tick 共享同一个设备时间戳 TS）。
  - sample_end：STOP 停进程 → host pull raw → 通用引擎解析成
    <name>_samples.csv（首列 host_ts=设备日期秒）。

解析引擎只有两类，与协议无关：
  - kv 引擎：任何 "key value" / "key=value" 行 → 按 probe.keys 过滤成列；
  - rows 引擎：任何 "标签对… + 尾部整数序列" 的行表 → 按 probe.label_keys
    取标签拼列名（如 buddyinfo/pagetypeinfo），无需识别具体文件。

派生列（如 folio totals）不在这里算——通用采样器不感知某个协议的语义。
"""
from __future__ import annotations

import csv
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from exp_framework import transport



def probe_dir(serial: str) -> str:
    """设备侧放采样脚本/原始数据的目录：传输的暂存目录下的 cycle_probe/。"""
    return f"{transport.scratch_dir(serial)}/cycle_probe"


def _probe_script(serial: str) -> str:
    return f"{probe_dir(serial)}/sampler.sh"


def _stop_file(serial: str) -> str:
    return f"{probe_dir(serial)}/stop"


def _pid_file(serial: str) -> str:
    return f"{probe_dir(serial)}/sampler.pid"


def _hb_file(serial: str) -> str:
    return f"{probe_dir(serial)}/heartbeat"
HEARTBEAT_INTERVAL_S = 25
HEARTBEAT_TTL_S = 90
DEFAULT_INTERVAL_S = 60

def _adb(serial: str, cmd: str, timeout_s: int = 30) -> str:
    return str(transport.shell_root(serial, cmd, timeout_s=timeout_s,
                                        check=False))


# ---------------------------------------------------------------- probe 归一化

def norm_probe(p: Dict[str, Any], default_interval: int = DEFAULT_INTERVAL_S
               ) -> Dict[str, Any]:
    """缺省补齐；非法字段抛 ValueError。"""
    kind = str(p.get("kind", ""))
    if kind not in ("file", "files", "dir", "stream", "cmd"):
        raise ValueError(f"bad probe kind {kind!r} (file/files/dir/stream/cmd)")
    name = str(p.get("name", ""))
    if not name:
        raise ValueError("probe missing name")
    if kind in ("stream", "cmd"):
        pr = dict(p)
        pr.update({"name": name, "kind": kind, "interval_s": 0})
        if kind == "stream":
            if not str(p.get("path", "")):
                raise ValueError(f"probe {name}: stream kind needs path")
            pr["out"] = str(p.get("out", f"{name}.txt"))
            return pr
        if not str(p.get("cmd", "")):
            raise ValueError(f"probe {name}: cmd kind needs cmd")
        stage = str(p.get("stage", "stop"))
        if stage not in ("start", "stop"):
            raise ValueError(f"probe {name}: cmd stage must be start/stop")
        pr["stage"] = stage
        pr["out"] = str(p.get("out", ""))
        return pr
    out = str(p.get("out", f"{name}_samples.csv"))
    if "interval_s" in p:
        interval_s = max(1, int(p["interval_s"] or default_interval))
    else:
        interval_s = max(1, default_interval)
    pr = dict(p)
    pr.update({"name": name, "kind": kind, "out": out,
               "interval_s": interval_s})
    if kind == "file" and not str(p.get("path", "")):
        raise ValueError(f"probe {name}: file kind needs path")
    if kind == "files" and not str(p.get("path_template", "")):
        raise ValueError(f"probe {name}: files kind needs path_template")
    if kind == "dir" and not str(p.get("path", "")):
        raise ValueError(f"probe {name}: dir kind needs path")
    keys = list(p.get("keys") or [])
    pr["keys"] = keys
    pr["cols"] = list(p.get("cols") or keys)
    if len(pr["cols"]) != len(keys):
        raise ValueError(f"probe {name}: cols 长度须与 keys 一致")
    pr["extra_paths"] = list(p.get("extra_paths") or [])
    parse = str(p.get("parse", "kv"))
    if parse not in ("kv", "rows"):
        raise ValueError(f"bad probe parse {parse!r} (kv/rows)")
    if parse == "rows":
        lbl = list(p.get("label_keys") or [])
        if not lbl:
            raise ValueError(f"probe {name}: rows parse needs label_keys")
        pr["label_keys"] = lbl
    pr["parse"] = parse
    return pr


def visible_probes(cycle_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """返回启用的 probe 列表（已 norm）。interval_s：probe 自带 > 全局 > 60。"""
    global_iv = int(cycle_cfg.get("interval_s", 0) or 0)
    default_iv = global_iv if global_iv > 0 else DEFAULT_INTERVAL_S
    probes = []
    for p in cycle_cfg.get("probes", []) or []:
        if not isinstance(p, dict):
            continue
        if not p.get("enabled", False):
            continue
        probes.append(norm_probe(p, default_iv))
    return probes


def vmstat_probe_keys(sample_cfg: Dict[str, Any]) -> List[str]:
    """从合并后的 sample_config 取 vmstat 的 keys（未启用/缺省为空）。"""
    v = sample_cfg.get("vmstat") or {}
    if not v.get("enabled", False):
        return []
    return list(v.get("keys") or [])


# ---------------------------------------------------------------- 设备脚本生成

def _cat(path: str) -> str:
    return f"cat {path} 2>/dev/null"


def _probe_read_block(p: Dict[str, Any]) -> str:
    """单个 probe 的一次采样 shell 片段（echo TS 由外层处理）。

    dir/files 每 key 输出一行 "key value"（设备端不解析，host kv 引擎直接吃）。
    """
    kind, keys = p["kind"], p["keys"]
    lines: List[str] = []
    if kind == "file":
        lines.append(_cat(str(p["path"])))
    elif kind == "dir":
        for k in keys:
            lines.append(f'echo "{k} $({_cat(str(p["path"]) + "/" + k)})"')
    else:  # files
        for k in keys:
            lines.append(f'echo "{k} $({_cat(str(p["path_template"]).format(key=k))})"')
    for x in p.get("extra_paths", []):
        lines.append(_cat(str(x)))
    return "\n    ".join(lines)


def build_probe_script(probes: List[Dict[str, Any]], serial: str) -> str:
    """生成设备端统一采样循环脚本（mksh）；每秒 tick，per-probe 到点采样。"""
    blocks: List[str] = []
    for p in probes:
        if p["kind"] in ("stream", "cmd"):
            continue
        read_block = _probe_read_block(p)
        blocks.append(
            f'  if [ $(($ticks % {p["interval_s"]})) -eq 0 ]; then\n'
            f'    {{ echo "TS $ts";\n    {read_block}\n'
            f'    }} >> {probe_dir(serial)}/raw/{p["name"]}.log\n'
            f'  fi')
    intervals = "\n\n".join(blocks)
    return f"""#!/system/bin/sh
# generated unified probe sampler (cycle_sample)
DIR={probe_dir(serial)}
STOP=$DIR/stop
HB=$DIR/heartbeat
PID=$DIR/sampler.pid
mkdir -p $DIR/raw
rm -f "$STOP" "$PID"
rm -f $DIR/raw/*.log
echo $$ > "$PID"
touch "$HB"
ticks=0
while [ ! -e "$STOP" ]; do
  ts=$(date +%s)

{intervals}

  ticks=$((ticks + 1))
  hb_age=$(( $(date +%s) - $(stat -c %Y "$HB" 2>/dev/null || echo 0) ))
  [ "$hb_age" -gt {HEARTBEAT_TTL_S} ] && break
  sleep 1
done
exit 0
"""


# ---------------------------------------------------------------- 启动/停止

def _start_device_sampler(serial: str, script_text: str) -> None:
    _adb(serial, f"mkdir -p {probe_dir(serial)}/raw; chmod 777 {probe_dir(serial)}")
    local = Path("/tmp/opencode/cycle_probe_sampler.sh")
    local.write_text(script_text, encoding="utf-8")
    cp = transport.push(serial, local, _probe_script(serial), timeout_s=60)
    if cp.returncode != 0:
        raise RuntimeError(f"probe sampler push failed: {cp.stderr}")
    _adb(serial, f"chmod 755 {_probe_script(serial)}")
    _adb(serial, f"(setsid sh {_probe_script(serial)} </dev/null >/dev/null 2>&1 &)")


def _start_stream_probe(serial: str, p: Dict[str, Any]) -> None:
    """整轮后台 cat（阻塞流）；pid 文件记录 exec 后的 cat 进程，stop 时 kill。"""
    name = p["name"]
    _adb(serial, f"mkdir -p {probe_dir(serial)}/raw")
    _adb(serial, f"rm -f {probe_dir(serial)}/raw/{name}.txt {probe_dir(serial)}/raw/{name}.pid")
    _adb(serial,
         f"setsid sh -c 'echo $$ > {probe_dir(serial)}/raw/{name}.pid; "
         f"exec cat {p['path']} > {probe_dir(serial)}/raw/{name}.txt 2>/dev/null' "
         f"</dev/null >/dev/null 2>&1 &")


def _stop_stream_probe(serial: str, p: Dict[str, Any], out_dir: Path) -> int:
    name = p["name"]
    pid = _adb(serial, f"cat {probe_dir(serial)}/raw/{name}.pid 2>/dev/null").strip()
    if pid.isdigit():
        _adb(serial, f"kill {pid} 2>/dev/null; true")
    text = _adb(serial, f"cat {probe_dir(serial)}/raw/{name}.txt 2>/dev/null",
                timeout_s=120)
    (out_dir / p["out"]).write_text(text, encoding="utf-8")
    return len(text.splitlines())


def _run_cmd_probe(serial: str, p: Dict[str, Any], out_dir: Path) -> int:
    text = _adb(serial, str(p["cmd"]), timeout_s=120)
    if p.get("out"):
        (out_dir / p["out"]).write_text(text, encoding="utf-8")
    return len(text.splitlines())


def start_cycle_probes(serial: str, out_dir: Path, cycle_cfg: Dict[str, Any],
                       stop_event) -> List[threading.Thread]:
    """部署并启动设备端统一采样；返回心跳线程列表（随 stop_event 停止）。

    返回空列表 = 未启用任何 probe（无采样）。
    """
    probes = visible_probes(cycle_cfg)
    if not probes:
        return []
    for p in probes:
        if p["kind"] == "cmd" and p.get("stage") == "start":
            _run_cmd_probe(serial, p, out_dir)
    for p in probes:
        if p["kind"] == "stream":
            _start_stream_probe(serial, p)
    script = build_probe_script(probes, serial)
    _start_device_sampler(serial, script)
    script_local = out_dir / "cycle_probe_sampler.sh"
    script_local.write_text(script, encoding="utf-8")

    heartbeat_stop = threading.Event()
    try:
        stop_event.add(heartbeat_stop)
    except AttributeError:
        pass

    def _hb():
        # 看 stop_event 本身（会话的 combined_stop = 全局 stop ∪ 本会话 local_stop），而不只看私有的 heartbeat_stop：
        # CycleSample.stop() 只置位 local_stop（不能置位 combined_stop，那会让 manifest 记成 stopped），
        # 以前心跳线程因此不退出，stop() 里的 join(timeout=10) 每次白等满 10 秒。
        while not (heartbeat_stop.is_set() or stop_event.is_set()):
            _adb(serial, f"touch {_hb_file(serial)}", timeout_s=15)
            stop_event.wait(HEARTBEAT_INTERVAL_S)

    hb = threading.Thread(target=_hb, name=f"cycle_hb_{serial}", daemon=True)
    hb.start()
    return [hb]


def _wait_stopped(serial: str, timeout_s: float = 20) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        pid = _adb(serial, f"cat {_pid_file(serial)} 2>/dev/null").strip()
        if not pid or not pid.isdigit():
            return
        alive = _adb(serial, f"kill -0 {pid} 2>/dev/null && echo yes").strip()
        if alive != "yes":
            return
        time.sleep(1)


def stop_cycle_probes(serial: str, out_dir: Path, cycle_cfg: Dict[str, Any],
                      warnings: Optional[List[str]] = None) -> Dict[str, int]:
    """停设备端采样，pull raw 日志并解析成 <name>_samples.csv。

    返回 {probe_name: 样本行数}；未启用的 probe 不在结果里。
    warnings：给了就把“读不到/无数据”的采样源写进去（不静默——权限被拒的源
    否则只会留下一个空单元格 CSV，用户看不出数据是废的）。
    """
    probes = visible_probes(cycle_cfg)
    result: Dict[str, int] = {}
    if not probes:
        return result
    _adb(serial, f"touch {_stop_file(serial)}")
    _wait_stopped(serial)
    for p in probes:
        if p["kind"] == "cmd" and p.get("stage") == "stop":
            result[p["name"]] = _run_cmd_probe(serial, p, out_dir)
    for p in probes:
        if p["kind"] == "stream":
            result[p["name"]] = _stop_stream_probe(serial, p, out_dir)
    for p in probes:
        if p["kind"] in ("stream", "cmd"):
            continue
        raw_text = _adb(serial, f"cat {probe_dir(serial)}/raw/{p['name']}.log 2>/dev/null",
                        timeout_s=30)
        # 原始样本与过滤后的样本都留档：CSV 只保留声明列，事后再想换指标/看全量
        # 时不必重跑实验。不允许出现“只存过滤后数据”的采样源。
        if p["name"] == "vmstat":
            (out_dir / "vmstat_raw.txt").write_text(raw_text, encoding="utf-8")
            (out_dir / "vmstat_filtered.txt").write_text(
                filter_vmstat_text(raw_text, p.get("keys") or []), encoding="utf-8")
        else:
            keys = list(p.get("keys") or [])
            (out_dir / f"{p['name']}_raw.txt").write_text(raw_text, encoding="utf-8")
            (out_dir / f"{p['name']}_filtered.txt").write_text(
                raw_text if not keys else filter_kv_text(raw_text, keys), encoding="utf-8")
        n = _parse_raw_to_csv(raw_text, p, out_dir / p["out"], warnings)
        result[p["name"]] = n
    _adb(serial, f"rm -f {_stop_file(serial)} {_pid_file(serial)}")
    return result


def filter_kv_text(raw_text: str, keys: Sequence[str]) -> str:
    """按 keys 过滤 kv 类原始采样文本（`Key: value` 行），保留 TS 分隔行。

    keys 为空 = 未声明过滤，原样返回。
    """
    keep = set(keys)
    out = []
    for line in raw_text.splitlines():
        if line.startswith("TS ") or not line.strip():
            out.append(line)
            continue
        name = line.split(":", 1)[0].strip()
        if name in keep:
            out.append(line)
    return "\n".join(out) + "\n"


def filter_vmstat_text(raw_text: str, keys: Sequence[str]) -> str:
    """按 keys 过滤原始 vmstat 采样文本，保留 TS 分隔行。

    keys 为空 = 未声明过滤（采全量），原样返回——避免“过滤后啥也不剩”的误解。
    """
    if not keys:
        return raw_text
    keep = set(keys)
    out: List[str] = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s or _TS_RE.match(s):
            out.append(line)
            continue
        key = s.replace("=", " ").split(None, 1)[0]
        if key in keep:
            out.append(line)
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- host 解析

_TS_RE = re.compile(r"^TS (\d+)\s*$")


def _split_blocks(raw_text: str) -> List[Tuple[int, List[str]]]:
    blocks: List[Tuple[int, List[str]]] = []
    cur_ts: Optional[int] = None
    cur: List[str] = []
    for line in raw_text.splitlines():
        m = _TS_RE.match(line.strip())
        if m:
            if cur_ts is not None:
                blocks.append((cur_ts, cur))
            cur_ts, cur = int(m.group(1)), []
            continue
        cur.append(line)
    if cur_ts is not None:
        blocks.append((cur_ts, cur))
    return blocks


def _kv_of(lines: Sequence[str]) -> Dict[str, str]:
    """通用 kv 提取：'key value' 或 'key=value' 行。"""
    out: Dict[str, str] = {}
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if "=" in s:
            k, _, v = s.partition("=")
        else:
            parts = s.split(None, 1)
            if len(parts) < 2:
                continue
            k, v = parts
        # /proc/meminfo 的键带尾冒号（MemFree:），统一去掉，keys 可以写干净名字
        out[k.strip().rstrip(":")] = v.strip()
    return out


def _to_int(v: str) -> Optional[int]:
    # meminfo 的值带单位（"123456 kB"），取前导整数；纯数字行行为不变
    m = re.match(r"^-?\d+", str(v).strip())
    return int(m.group(0)) if m else None


def _rows_of(lines: Sequence[str], label_keys: Sequence[str]) -> Dict[str, Any]:
    """通用行表引擎：行 = 若干 (key, value) 标签对 + 尾部整数序列。

    列名 = 各 label_keys 对应值的 "_" 拼接 + "_o{序号}"；同一文件的多个
    标签行（不同 zone/type）合并成多列。标签缺失或无数值列的行被跳过。
    """
    cols: Dict[str, Any] = {}
    int_re = re.compile(r"^-?\d+$")
    for line in lines:
        toks = line.split()
        if not toks:
            continue
        i = len(toks)
        while i > 0 and int_re.match(toks[i - 1]):
            i -= 1
        ints = [int(x) for x in toks[i:]]
        if not ints:
            continue
        head = toks[:i]
        pairs = {head[j].rstrip(","): head[j + 1].rstrip(",")
                 for j in range(0, len(head) - 1, 2)}
        lbl = [pairs.get(k) for k in label_keys]
        if not all(lbl):
            continue
        prefix = "_".join(str(x) for x in lbl)
        for n, v in enumerate(ints):
            cols[f"{prefix}_o{n}"] = v
    return cols


def _row_values(p: Dict[str, Any], lines: List[str]) -> Dict[str, Any]:
    """按 parse 类型把一次采样块解析成行；两个通用引擎：kv / table。"""
    parse = str(p.get("parse", "kv"))
    cols: Dict[str, Any] = {}

    if parse == "kv":
        kv = _kv_of(lines)
        keys = p["keys"] or list(kv.keys())
        for i, k in enumerate(keys):
            # _kv_of 的键一律是字符串；keys 可能是整数（cpufreq 的 cpu 编号 0..7）。
            # 不转成字符串就永远取不到：cpufreq 的 CSV 曾因此从来都是空的（真机 1A 上暴露）。
            col = p["cols"][i] if p["cols"] and i < len(p["cols"]) else str(k)
            cols[col] = _to_int(kv.get(str(k), ""))

    else:  # rows: 标签对… + 尾部整数序列（buddyinfo/pagetypeinfo 同引擎）
        cols.update(_rows_of(lines, p.get("label_keys") or []))

    return cols


def _parse_raw_to_csv(raw_text: str, p: Dict[str, Any], out_csv: Path,
                      warnings: Optional[List[str]] = None) -> int:
    """raw log → <name>_samples.csv；返回样本行数。

    列 = 所有样本列名按首次出现顺序的并集（首个样本读失败不能让列丢光）。
    没有样本 / 部分样本整块无有效数据 → 写进 warnings（调用方决定怎么呈现）。
    """
    blocks = _split_blocks(raw_text)
    name = p.get("name", "?")
    if not blocks:
        try:
            out_csv.unlink(missing_ok=True)
        except Exception:
            pass
        if warnings is not None:
            warnings.append(f"采样源 {name}: 设备端没有产生任何样本"
                            f"（读取失败/无权限/路径不存在/运行时间过短？），未生成 {out_csv.name}")
        return 0

    parsed = [(ts, _row_values(p, lines)) for ts, lines in blocks]
    keys: List[str] = []
    for _, vals in parsed:
        for k in vals:
            if k not in keys:
                keys.append(k)
    header = ["host_ts"] + keys
    empty = sum(1 for _, vals in parsed
                if not any(v not in (None, "") for v in vals.values()))
    if empty and warnings is not None:
        warnings.append(f"采样源 {name}: {empty}/{len(parsed)} 个样本没有任何有效数据"
                        f"（读取被拒/节点不存在？），{out_csv.name} 中对应行为空")

    rows: List[Dict[str, Any]] = []
    for ts, vals in parsed:
        row: Dict[str, Any] = {"host_ts": ts}
        for k in keys:
            row[k] = vals.get(k, "")
        rows.append(row)

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        w.writerows(rows)
    return len(rows)