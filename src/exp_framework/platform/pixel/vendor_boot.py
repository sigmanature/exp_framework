"""rebuild_vendor_boot — 官方 bootarg 表 + 自编译片段组装 vendor_boot（核心实现）。

原理（用户确认的最终形态，无 unpack 设备/改镜像逻辑）：
  vendor_boot = dtb + main ramdisk + dlkm ramdisk + vendor_cmdline + bootconfig
  - vendor_cmdline / bootconfig 官方表：默认仓库 references/vendor_boot_official/，
    可用环境变量 VENDOR_BOOT_OFFICIAL_DIR 覆盖（换 Android build 只换表）
  - dtb / dlkm ramdisk：我们 Kleaf 编译产物——由调用方显式传入（CLI --dtb /
    --ramdisk-dlkm，或 env SELF_BUILT_VENDOR_BOOT_DIST 指定 dist 目录）
  - main ramdisk：设备 dump（含 magisk），留档目录 env VENDOR_BOOT_ARCHIVE_DIR
    （默认 ~/.worklog/vendor_boot_images）
  - bootconfig = 官方键 + kernel{注入参数...}

路径不耦合：本模块不硬编码任何机器路径——工具、官方表、自编译片段、留档目录
全部经参数 / 环境变量注入，缺省仅回退到"约定目录"（~/.worklog、仓库 references）。

本模块同时是 kernel_boot_utils boot_params 校验链的重打包后端：
boot 参数不匹配 → repackage_boot_params() 用官方表 + 自编译片段重组 → flash。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[4]   # exp_framework 仓库根
VENDOR_BOOT_B = "/dev/block/by-name/vendor_boot_b"
DUMP_PATH = "/data/local/tmp/vb_dump.img"
DEFAULT_ARCHIVE_DIR = Path.home() / ".worklog" / "vendor_boot_images"
DEFAULT_RAMDISK_MAIN_NAME = "ramdisk00_magisk.img"

# mkbootimg 结构参数（照抄 cp2a 官方 vendor_boot 组装命令，保持一致）
MKBOOTIMG_BASE_ARGS = [
    "--header_version", "4",
    "--pagesize", "0x00000800",
    "--base", "0x00000000",
    "--kernel_offset", "0x10008000",
    "--ramdisk_offset", "0x11000000",
    "--tags_offset", "0x10000100",
    "--dtb_offset", "0x0000000011f00000",
]


def _host_tool(name: str) -> str:
    """mkbootimg/unpack_bootimg 定位：ANDROID_HOST_BIN 目录 → PATH → prebuilts 兜底。"""
    env_dir = os.environ.get("ANDROID_HOST_BIN")
    if env_dir:
        cand = Path(env_dir) / name
        if cand.exists():
            return str(cand)
    found = shutil.which(name)
    if found:
        return found
    # 兜底：$PIXEL/prebuilts/kernel-build-tools/*/bin/<name>
    # （scheduler 若非从带 ANDROID_HOST_BIN 的 shell 启动，靠这条也能找到）
    pixel = os.environ.get("PIXEL")
    if pixel:
        for d in sorted((Path(pixel) / "prebuilts" / "kernel-build-tools").glob("*/bin")):
            cand = d / name
            if cand.exists():
                return str(cand)
    raise RuntimeError(
        f"找不到 {name}：设置 ANDROID_HOST_BIN 目录或加入 PATH")


def official_dir() -> Path:
    """官方 bootarg 表目录（换 Android build 时整体替换该目录内容）。"""
    d = os.environ.get("VENDOR_BOOT_OFFICIAL_DIR")
    return Path(d) if d else REPO_ROOT / "references" / "vendor_boot_official"


def official_table(name: str) -> Path:
    return official_dir() / name


def archive_dir() -> Path:
    """留档目录（ramdisk-main dump 等）：env 优先，默认 ~/.worklog。"""
    d = os.environ.get("VENDOR_BOOT_ARCHIVE_DIR")
    return Path(d) if d else DEFAULT_ARCHIVE_DIR


def ramdisk_main_archive() -> Path:
    return archive_dir() / DEFAULT_RAMDISK_MAIN_NAME


def _read_table(path: Path) -> str:
    """读官方表文件（去掉 # 注释行）。"""
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    return "\n".join(lines)


def _injected_value(p: Dict[str, str]) -> str:
    """这一项写进 bootconfig kernel{} 的值。

    1) 旧条目显式写了 value → 用它（deprecated，只为兼容既有配置）；
    2) expected 形如 "<param>=<v>" → 写成 "<param> = <v>"，取 '=' 后面那段
       （注入值和参数名不同的情况，如 cgroup_disable=memory）；
    3) 其余 → expected 本身就是值（expected="16K:never" → thp_anon = 16K:never）。
    """
    if p.get("value") is not None:
        return str(p["value"])
    expected = str(p["expected"]).strip()
    prefix = f"{p['param']}="
    if expected.startswith(prefix) and len(expected) > len(prefix):
        return expected[len(prefix):]
    return expected


def build_bootconfig_text(params: Sequence[Dict[str, str]],
                         overrides: Optional[Dict[str, str]] = None) -> str:
    """官方 bootconfig 键 + kernel{param=value...}。

    overrides：直接改官方表里的键（同键覆盖，不在表里的追加）。用于
    androidboot.* 这类必须唯一、不能靠 kernel{} 追加的键——两处同时出现时
    init 取哪个值没有保证。

    注入值见 _injected_value；absent 的项不注入（它要求的是这个参数不存在）。
    """
    lines = _read_table(official_table("bootconfig.txt")).splitlines()
    left = dict(overrides or {})
    out = []
    for ln in lines:
        key = ln.split("=", 1)[0].strip()
        if key in left:
            out.append(f"{key}={left.pop(key)}")
        else:
            out.append(ln)
    out.extend(f"{k}={v}" for k, v in left.items())
    text = "\n".join(out) + "\n"
    body = "\n".join(f"{p['param']} = {_injected_value(p)}"
                     for p in params if not p.get("absent"))
    if body:
        text += f"kernel {{\n{body}\n}}\n"
    return text


def _dtb_tool(name: str) -> str:
    """dtc 配套工具（fdtget/fdtput）定位：PATH 优先，缺了直接报错。"""
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"找不到 {name}（需要 device-tree-compiler 提供的 fdt 工具）")
    return found


def drop_bootargs_tokens(text: str, drop: Sequence[str]) -> tuple[str, list[str]]:
    """从 cmdline 文本里按 token 删除参数（`foo` 同时匹配 `foo=...`）。

    返回 (新文本, 实际删掉的 token)。只按整 token 匹配，避免误删前缀相同的别的参数。
    """
    drops = [d for d in drop if d]
    keep, removed = [], []
    for tok in text.split():
        if any(tok == d or tok.startswith(d + "=") for d in drops):
            removed.append(tok)
        else:
            keep.append(tok)
    return " ".join(keep), removed


def split_fdt_blobs(data: bytes) -> list[bytes]:
    """把可能由多个 FDT 拼接的 dtb.img 拆成 blobs（Pixel 的 dtb.img 常含 2 份，
    按 soc_id 区分 EVT；只改第一份会丢掉第二份，bootloader 会选错 DT）。"""
    import struct
    blobs, off = [], 0
    while True:
        off = data.find(b"\xd0\x0d\xfe\xed", off)
        if off < 0:
            break
        size = struct.unpack(">I", data[off + 4:off + 8])[0]
        if size <= 0 or off + size > len(data):
            raise RuntimeError(f"dtb blob @{off} 长度非法: {size}")
        blobs.append(data[off:off + size])
        off += size
    if not blobs:
        raise RuntimeError("dtb.img 里找不到 FDT magic")
    return blobs


def patch_dtb_bootargs(dtb_in: Path, drop: Sequence[str], out: Path) -> Path:
    """删掉 DTB(可能多份) chosen/bootargs 里指定 token；无匹配时原样返回。"""
    fdtget, fdtput = _dtb_tool("fdtget"), _dtb_tool("fdtput")
    data = Path(dtb_in).read_bytes()
    blobs = split_fdt_blobs(data)
    patched, removed_all = [], []
    with tempfile.TemporaryDirectory() as td:
        for idx, blob in enumerate(blobs):
            src = Path(td) / f"blob{idx}.dtb"
            dst = Path(td) / f"blob{idx}_patched.dtb"
            src.write_bytes(blob)
            cur = subprocess.run([fdtget, "-t", "s", str(src), "/chosen", "bootargs"],
                                 capture_output=True, text=True, check=False)
            if cur.returncode != 0:
                patched.append(blob)
                continue
            new, removed = drop_bootargs_tokens(cur.stdout.strip(), drop)
            if not removed:
                patched.append(blob)
                continue
            dst.write_bytes(blob)
            subprocess.run([fdtput, "-t", "s", str(dst), "/chosen", "bootargs", new],
                           check=True, timeout=60)
            patched.append(dst.read_bytes())
            removed_all.append(f"blob{idx}:{removed}")
    if not removed_all:
        print(f"  dtb bootargs 无需删除（{list(drop)} 未出现）: {dtb_in}", flush=True)
        return dtb_in
    out.write_bytes(b"".join(patched))
    print(f"  dtb bootargs 删除 {removed_all}（{len(patched)} 份 blob 已拼接保留）", flush=True)
    return out


def assemble(dtb: Path, ramdisk_main: Path, ramdisk_dlkm: Path,
             params: Sequence[Dict[str, str]], out: Path,
             drop_bootargs: Sequence[str] = (),
             bootconfig_overrides: Optional[Dict[str, str]] = None,
             drop_vendor_cmdline: Sequence[str] = ()) -> Path:
    """官方表 + 三个输入片段 → mkbootimg 组装。"""
    cmdline = _read_table(official_table("vendor_cmdline.txt")).strip()
    if drop_vendor_cmdline:
        cmdline, removed = drop_bootargs_tokens(cmdline, list(drop_vendor_cmdline))
        print(f"  vendor_cmdline 删除 {removed}", flush=True)
    with tempfile.TemporaryDirectory() as td:
        bc = Path(td) / "bootconfig"
        bc.write_text(build_bootconfig_text(params, bootconfig_overrides),
                      encoding="utf-8")
        if drop_bootargs:
            dtb = patch_dtb_bootargs(Path(dtb), list(drop_bootargs),
                                     Path(td) / "dtb_patched.img")
        cmd = ([_host_tool("mkbootimg")] + MKBOOTIMG_BASE_ARGS
               + ["--vendor_cmdline", cmdline,
                  "--board", "",
                  "--dtb", str(dtb),
                  "--vendor_bootconfig", str(bc),
                  "--ramdisk_type", "1", "--ramdisk_name", "",
                  "--vendor_ramdisk_fragment", str(ramdisk_main),
                  "--ramdisk_type", "3", "--ramdisk_name", "dlkm",
                  "--vendor_ramdisk_fragment", str(ramdisk_dlkm),
                  "--vendor_boot", str(out)])
        subprocess.run(cmd, check=True, timeout=180)
    print(f"  vendor_boot 组装完成（官方表+自编译片段）: {out}", flush=True)
    return out


def dump_ramdisk_main(serial: str, out: Path) -> Path:
    """dd 设备 vendor_boot 槽 → 取 main ramdisk（含 magisk）→ 留档 out。

    只需 dump 一次；之后 assemble 永久复用该留档。
    """
    subprocess.run(["adb", "-s", serial, "shell",
                    f"dd if={VENDOR_BOOT_B} of={DUMP_PATH} bs=4k"],
                   capture_output=True, timeout=120, check=False)
    with tempfile.TemporaryDirectory() as td:
        pulled = Path(td) / "vb.img"
        subprocess.run(["adb", "-s", serial, "pull", DUMP_PATH, str(pulled)],
                       capture_output=True, timeout=120, check=True)
        unpack = Path(td) / "unpack"
        unpack.mkdir()
        subprocess.run([_host_tool("unpack_bootimg"),
                        "--boot_img", str(pulled), "--out", str(unpack),
                        "--format=mkbootimg"],
                       capture_output=True, timeout=60, check=True)
        src = unpack / "vendor_ramdisk00"
        if not src.exists():
            raise RuntimeError("dump 镜像里没有 vendor_ramdisk00（main fragment）")
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cp", str(src), str(out)], check=True)
    print(f"  ramdisk-main 留档: {out} ({out.stat().st_size} B)", flush=True)
    return out


def ensure_ramdisk_main(serial: str, archive: Optional[Path] = None) -> Path:
    """ramdisk-main 留档存在则复用，否则从设备 dump 一次。"""
    target = archive or ramdisk_main_archive()
    if target.exists():
        return target
    return dump_ramdisk_main(serial, target)


def repackage_boot_params(serial: str,
                          params: Sequence[Dict[str, str]],
                          out_img: Path,
                          dist_dir: Optional[Path] = None,
                          archive: Optional[Path] = None,
                          drop_bootargs: Sequence[str] = ()) -> Path:
    """框架 boot_params 校验链路后端：官方表 + 自编译片段组装新 vendor_boot。

    params: [{"param", "expected"}, ...]（bootconfig kernel 块注入）。
    dist_dir：自编译 Kleaf 产物目录（dtb.img / initramfs.img），缺省取 env
    SELF_BUILT_VENDOR_BOOT_DIST，再缺省报错（不硬编码路径）。
    archive：ramdisk-main 留档文件/目录，缺省取 env VENDOR_BOOT_ARCHIVE_DIR
    或 ~/.worklog/vendor_boot_images。
    """
    if dist_dir is None:
        env_dist = os.environ.get("SELF_BUILT_VENDOR_BOOT_DIST")
        if not env_dist:
            raise RuntimeError(
                "需要自编译片段目录：传 dist_dir 或设 "
                "SELF_BUILT_VENDOR_BOOT_DIST（含 dtb.img + initramfs.img）")
        dist_dir = Path(env_dist)
    dtb = dist_dir / "dtb.img"
    dlkm = dist_dir / "initramfs.img"
    if not dtb.exists() or not dlkm.exists():
        raise RuntimeError(f"自编译片段缺失: {dist_dir} 需要 dtb.img + initramfs.img")
    main = ensure_ramdisk_main(serial, archive=archive)
    return assemble(dtb, main, dlkm, params, out_img,
                    drop_bootargs=drop_bootargs)


def main(argv: Sequence[str] = None) -> int:
    import argparse
    p = argparse.ArgumentParser(
        description="官方 bootarg 表 + 自编译片段组装 vendor_boot")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("assemble")
    a.add_argument("--dtb", required=True)
    a.add_argument("--ramdisk-main", required=True)
    a.add_argument("--ramdisk-dlkm", required=True)
    a.add_argument("--param", action="append", default=[], metavar="K=V",
                   help="bootconfig kernel 注入参数，可多次（如 fs_disable_large_folio=0）")
    a.add_argument("--bootconfig-set", action="append", default=[], metavar="K=V",
                   help="覆盖官方 bootconfig 表里的键（如 androidboot.load_modules_parallel=false）")
    a.add_argument("--drop-vendor-cmdline", action="append", default=[], metavar="ARG",
                   help="从官方 vendor_cmdline 表删除的 token，可多次（如 cgroup.memory）")
    a.add_argument("--drop-bootarg", action="append", default=[], metavar="ARG",
                   help="从 DTB chosen/bootargs 删除的内核参数名，可多次（如 cgroup_disable）")
    a.add_argument("--out", required=True)

    d = sub.add_parser("dump-ramdisk-main")
    d.add_argument("--serial", required=True)
    d.add_argument("--out", required=True)

    args = p.parse_args(argv)
    if args.cmd == "assemble":
        params = []
        for kv in args.param:
            k, _, v = kv.partition("=")
            params.append({"param": k, "expected": v})
        overrides = {}
        for kv in args.bootconfig_set:
            k, _, val = kv.partition("=")
            overrides[k] = val
        assemble(Path(args.dtb), Path(args.ramdisk_main), Path(args.ramdisk_dlkm),
                 params, Path(args.out), drop_bootargs=args.drop_bootarg,
                 bootconfig_overrides=overrides,
                 drop_vendor_cmdline=args.drop_vendor_cmdline)
    else:
        dump_ramdisk_main(args.serial, Path(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
