"""pixel platform：命令式设备准备（冷却 + 锁频）与收拾（解频 + lmkd 恢复）。

只承载命令式动作；sysctl/采样/knob 校验走框架声明式轴。配置取
config.platform.config（老 schema 由 config.py shim 合成）：
    cooldown  (bool, 默认 False)：prepare 前执行冷却（framework-stop +
              cleanup_after_boot + 锁低频）
    lock_freq (bool, 默认 False)：prepare 前执行锁频 75%（域名锁）
cooldown 或 lock_freq 任一为真 → 每轮 prepare 前调用
device_prep.prepare_cooldown_and_lock（与旧 memstress.prepare 参数完全一致），
teardown 时解频 + start lmkd（与旧 memstress.cleanup 命令序列一致）。
"""
from exp_framework.experiment.platform import Platform, register_platform
from exp_framework.utils import adb_utils
from exp_framework.utils import device_prep


@register_platform("pixel")
class Pixel(Platform):
    def _needs_device_prep(self) -> bool:
        """是否执行冷却/锁频（老 memstress 行为 = cooldown & lock_freq）。"""
        return bool(self.cfg.get("cooldown") or self.cfg.get("lock_freq"))

    def prepare_device(self) -> dict:
        if self._needs_device_prep():
            device_prep.prepare_cooldown_and_lock(
                self.serial, out_dir=self.out_dir, retries=3,
                retry_sleep_s=2, stop_event=self.stop_event)
        return {}

    def teardown(self) -> None:
        if not self._needs_device_prep():
            return
        try:
            adb_utils.adb_shell_root(self.serial,
                                     device_prep.LOCK_FREQ_UNLOCK_CMD,
                                     timeout_s=10, check=False)
        except Exception:
            pass
        try:
            adb_utils.adb_shell_root(self.serial, "start lmkd",
                                     timeout_s=10, check=False)
        except Exception:
            pass

    def boot_cmdline(self, boot_params):
        return None