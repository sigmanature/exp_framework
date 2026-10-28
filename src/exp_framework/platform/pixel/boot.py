"""Pixel 的 boot 参数落实链：读回 → 不匹配则重打包 vendor_boot → fastboot 刷入 → 重启 → 回读。

**会刷机并重启设备。** 只想看当前值请用平台的 check_boot_params（通用读回在 utils/kernel_boot_utils.py）。
重打包的组装逻辑在 platform/pixel/vendor_boot.py。
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from exp_framework import transport
from exp_framework.utils.kernel_boot_utils import read_params


def read_params_and_repair(serial: str, params: List[Dict[str, Any]],
                           vendor_boot_dir: Optional[str] = None,
                           dist_dir: Optional[str] = None,
                           drop_bootargs: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Pixel 的 apply：读回；有不匹配 → 重打包 vendor_boot → 刷入 → 重启 → 回读。
    **会刷机并重启设备**。"""
    results = read_params(serial, params)
    if all(r["ok"] for r in results):
        return results
    print("  boot 参数不匹配 → 重打包 vendor_boot 并刷入重启", flush=True)
    img = repackage_vendor_boot(serial, params, vendor_boot_dir, dist_dir=dist_dir,
                                drop_bootargs=drop_bootargs)
    flash_and_reboot(serial, img)
    print("  重启完成，回读自检 boot 参数", flush=True)
    return read_params(serial, params)


def repackage_vendor_boot(serial: str, params: List[Dict[str, Any]],
                          vendor_boot_dir: str | None = None,
                          dist_dir: str | None = None,
                          archive_dir: str | None = None,
                          drop_bootargs: Optional[List[str]] = None) -> str:
    """boot 参数不匹配时的修复链：官方表 + 自编译片段组装新 vendor_boot。

    委托 exp_framework.platform.pixel.vendor_boot.repackage_boot_params：
      bootconfig = 官方键 + kernel{param=expected...}
      vendor_cmdline = 官方表原样（disable_dma32=on 等）
      dtb / dlkm ramdisk = 自编译 Kleaf 产物（dist_dir，或 env
        SELF_BUILT_VENDOR_BOOT_DIST；不硬编码路径）
      main ramdisk = 设备 dump 留档（archive_dir，或 env
        VENDOR_BOOT_ARCHIVE_DIR / ~/.worklog/vendor_boot_images）
    返回新 img 绝对路径。
    """
    from exp_framework.platform.pixel.vendor_boot import (archive_dir as default_archive,
                                                   ramdisk_main_archive)
    out_dir = Path(vendor_boot_dir) if vendor_boot_dir else default_archive()
    out_dir.mkdir(parents=True, exist_ok=True)
    names = "_".join(f"{p['param']}{p['expected']}" for p in params)
    if drop_bootargs:
        # 把删除项写进镜像名，避免和未删/删不同参数的镜像混淆
        names += "_drop_" + "_".join("".join(c if c.isalnum() else "_" for c in a)
                                     for a in drop_bootargs)
    # Include the serial: concurrent experiments on different devices used to
    # write the same path and overwrite each other's vendor_boot image.
    serial_tag = "".join(c if c.isalnum() else "_" for c in serial)
    new_img = out_dir / f"vendor_boot_my_{serial_tag}_{names}.img"

    archive_file = (Path(archive_dir) if archive_dir
                    else ramdisk_main_archive())
    from exp_framework.platform.pixel.vendor_boot import repackage_boot_params
    repackage_boot_params(serial, list(params), new_img,
                          dist_dir=Path(dist_dir) if dist_dir else None,
                          archive=archive_file,
                          drop_bootargs=list(drop_bootargs or []))
    return str(new_img)


def flash_and_reboot(serial: str, img: str) -> None:
    """重启进 bootloader → fastboot flash vendor_boot → 重启 → 等 boot 完成（launch 流程搬运）。"""
    subprocess.run(["adb", "-s", serial, "reboot", "bootloader"],
                   timeout=30, check=False)
    i = 0
    while i < 60:
        if subprocess.run(["fastboot", "devices"], capture_output=True,
                          text=True, timeout=15).stdout.find(serial) >= 0:
            break
        subprocess.run(["sleep", "1"], check=False)
        i += 1
    subprocess.run(["fastboot", "flash", "vendor_boot", img],
                   timeout=300, check=True)
    subprocess.run(["fastboot", "reboot"], timeout=30, check=False)
    subprocess.run(["adb", "wait-for-device"], timeout=600, check=False)
    i = 0
    while i < 300:
        booted = transport.shell(serial, "getprop sys.boot_completed",
                                     timeout_s=15, check=False).strip()
        if booted == "1":
            break
        subprocess.run(["sleep", "2"], check=False)
        i += 2
    subprocess.run(["sleep", "10"], check=False)
