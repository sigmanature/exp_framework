"""linux 平台：一台 Linux 主机或虚拟机（用 ssh 连，或就是运行 expf 的这台机器）。

它刻意做得很小——框架不替你准备这台机器，也不会重启或刷它：
  - prepare_device / teardown：什么都不做（机器要事先是你想测的状态）
  - config.sysctl_nodes：照常写入并回读（经所选传输，需要时用 root）
  - config.boot_params：只读检查，不匹配就中止实验（基类行为；Linux 主机上框架不会替你改启动参数、也不会重启）
  - sample_config：通用采样器可用（vmstat / buddyinfo / thermal / counters …）；只属于 Android 的
    （logcat / simpleperf / power / tasktime）会在校验阶段被拒绝
  - 后端：idle / prepare_only，以及你自己写的插件后端（例如编译内核）；memstress 等安卓专用后端同样被拒绝
  - config.precondition.restart：支持（平台侧实现见 reboot_device_and_wait：grub-reboot + systemctl reboot）

传输：ssh（默认）或 local。`exp_ctx.serial` 的写法随传输而定：ssh 是 `user@host`（或 ~/.ssh/config 里的别名），
local 随便取一个名字（如 `local`，UI 里固定为 local）。在配置里选传输：

    "transport": {"name": "ssh", "password_file": "~/.expf/pw"}     # 不写 = ssh 的默认设置
    "transport": {"name": "local"}
"""
import shlex
import time

from exp_framework.experiment.platform import Platform, register_platform


@register_platform("linux")
class LinuxHost(Platform):
    transports = ("ssh", "local")
    # ssh/local 拿不到历史设备、也没有 product 可查时的默认平台
    default_for = ("ssh", "local")
    target_os = "linux"
    description = ("Linux 主机/虚拟机（ssh 或本机）：不拉起、不重启，机器需事先准备好；"
                   "支持 sysctl_nodes、boot_params 只读检查和通用采样器")
    params = {
        "reboot_entry": {"type": "string", "default": "",
                         "description": "重启前用 grub-reboot 选择的一次性 GRUB 条目；空=直接重启"},
        "reboot_settle_s": {"type": "integer", "default": 30,
                            "description": "重启回来后等待的秒数"},
        "cpu_governor": {"type": "string", "default": "performance",
                         "description": "每轮把 cpu*/cpufreq/scaling_governor 写成它；空串=不碰 CPU"},
        "no_turbo": {"type": "string", "default": "1",
                     "description": "每轮写 intel_pstate/no_turbo（1=关 turbo）；空串=不碰 CPU"},
    }
    supports_restart = True

    @classmethod
    def sample_only_settings(cls):
        return {"cpu_governor": "", "no_turbo": ""}          # 只采样：不碰 CPU 调频 / turbo

    @classmethod
    def needs_root(cls, cfg) -> str:
        """每轮固定 CPU 调频 / 关 turbo 要写 sysfs；两项都置空串就“什么都不碰”，也就不需要 root。
        另外 precondition.restart 要 systemctl reboot，那一项由配置层的判定负责。"""
        parts = [n for n, key in (("cpu_governor", "cpu_governor"), ("no_turbo", "no_turbo")) if (cfg.get(key) or "").strip()]
        return ("每轮写 " + " / ".join(parts) + "（把 config.platform 里它们置为空串则不碰 CPU）") if parts else ""

    def prepare_device(self) -> dict:
        """每轮幂等：按 config.platform.cpu_governor / no_turbo 固定 CPU 调频状态，并回读记录。

        不配就不碰 CPU（默认行为不变）。这两项重启后会回到默认值，所以每轮都要重设。
        """
        gov = (self.cfg.get("cpu_governor") or "").strip()
        nt = (self.cfg.get("no_turbo") or "").strip()
        if not gov and not nt:
            return {}
        from exp_framework import transport

        if gov:
            transport.shell_root(
                self.serial,
                f"for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do "
                f"echo {shlex.quote(gov)} > $g; done",
                timeout_s=30, check=False)
        if nt:
            transport.shell_root(
                self.serial,
                f"echo {shlex.quote(nt)} > /sys/devices/system/cpu/intel_pstate/no_turbo",
                timeout_s=30, check=False)

        got_gov = transport.shell_root(
            self.serial, "cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor",
            timeout_s=15, check=False).strip()
        got_nt = transport.shell_root(
            self.serial, "cat /sys/devices/system/cpu/intel_pstate/no_turbo",
            timeout_s=15, check=False).strip()
        return {"cpu": {"governor": got_gov, "no_turbo": got_nt,
                        "want_governor": gov, "want_no_turbo": nt}}

    def reboot_device_and_wait(self, serial: str, stop_event=None,
                               timeout_s: int = 600) -> dict:
        """重启 → 等断开 → 等重新上线 → settle。

        reboot_entry 非空时先用 grub-reboot 指定一次性启动项（保证回到同一实验内核）。
        失败抛 RuntimeError；stop_event 置位则放弃（返回 {}）。
        """
        from exp_framework import transport
        from exp_framework.utils.signal_utils import sleep_interruptible

        entry = (self.cfg.get("reboot_entry") or "").strip()
        if entry:
            transport.shell_root(serial, f"grub-reboot {shlex.quote(entry)}",
                                 timeout_s=30)
            # grub-reboot 按标题精确匹配，找不到时 GRUB 会**静默**回落到默认项，
            # 于是内核对了、cmdline（memmap 之类）却不是实验要的那份。这里先读回核对。
            env = transport.shell_root(
                serial, "grub-editenv /boot/grub/grubenv list",
                timeout_s=15, check=False) or ""
            next_entry = ""
            for line in env.splitlines():
                if line.startswith("next_entry="):
                    next_entry = line.split("=", 1)[1].strip()
            if next_entry != entry:
                raise RuntimeError(
                    f"grub-reboot 未生效：next_entry={next_entry!r}，请求的是 "
                    f"{entry!r}。标题必须与 grub.cfg 里的 menuentry 完全一致"
                    f"（差一个空格就会静默回落到默认内核）")
        transport.shell_root(serial, "sync", timeout_s=60, check=False)
        transport.shell_root(serial, "systemctl reboot", timeout_s=20,
                             check=False)

        t0 = time.monotonic()
        # 先等旧连接真正断开
        while time.monotonic() - t0 < 180:
            if stop_event is not None and stop_event.is_set():
                return {}
            if not transport.is_online(serial):
                break
            time.sleep(2)
        # 再等重新上线
        while time.monotonic() - t0 < timeout_s:
            if stop_event is not None and stop_event.is_set():
                return {}
            if transport.is_online(serial):
                break
            time.sleep(3)
        else:
            raise RuntimeError(f"{serial} 重启后 {timeout_s}s 内未上线")

        settle = int(self.cfg.get("reboot_settle_s") or 0)
        if settle:
            sleep_interruptible(stop_event, settle)
        return {"rebooted": True, "reboot_entry": entry}
