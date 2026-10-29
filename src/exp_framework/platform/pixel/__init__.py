"""pixel platform：命令式设备准备（冷却 + 锁频）与收拾（解频 + lmkd 恢复）。

只承载命令式动作；sysctl/采样/knob 校验走框架声明式轴。配置取
config.platform（扁平设置；平台身份来自 config.exp_ctx.platform），键的完整声明见下面的 `params`
（`expf validate` 会按它校验：拼错的键、错误的类型都会报错，而不是静默不生效）。

cooldown 或 lock_freq 任一为真 → 每轮 prepare 前调用 prep.prepare_cooldown_and_lock，
teardown 时解频 + start lmkd。boot_params 不匹配时的重打包刷机链用 vendor_boot_* 两项。
"""
from exp_framework.experiment.platform import Platform, register_platform
from exp_framework import transport
from exp_framework.platform.pixel import prep


@register_platform("pixel")
class Pixel(Platform):
    transports = ("adb",)
    # aosp `adb devices -l` 的 product 字段（设备代号）。product 比 model（市场名/Pixel_6）稳定，
    # 也避免拿序列号格式去猜。新 Pixel 代号没列时可以补进来；没列的 product 由用户自己选平台。
    device_products = (
        "sailfish", "marlin", "walleye", "taimen", "blueline", "crosshatch",
        "bonito", "sargo", "flame", "coral", "sunfish", "bramble", "redfin",
        "barbet", "oriole", "raven", "bluejay", "panther", "cheetah", "lynx",
        "felix", "tangorpro", "shiba", "husky", "akita", "tokay", "caiman",
        "komodo", "comet", "tegu",
    )
    target_os = "android"
    description = "Pixel 6（oriole，user/userdebug 真机）：冷却 + 锁频，boot_params 不匹配时重打包 vendor_boot 刷机重启"
    params = {
        "cooldown": {"type": "boolean", "default": False,
                     "description": "每轮 prepare 前冷却：停 framework、空转降温到 VIRTUAL-SKIN 阈值、再锁频（需要 root）"},
        "lock_freq": {"type": "boolean", "default": False,
                      "description": "每轮 prepare 前锁频（global_freq_lock，需要 root）"},
        "lock_freq_percent": {"type": "integer", "default": 75,
                              "enum": [30, 40, 50, 75, 100],
                              "description": "锁频到各 cluster 最大频率的百分比；仅 lock_freq/cooldown 生效时使用"},
        "vendor_boot_dist_dir": {
            "type": "string",
            "description": "自编译 Kleaf 产物目录（含 dtb 与 dlkm ramdisk）。boot_params 与设备不一致、需要重打包 vendor_boot "
                           "刷机时才用；也可用环境变量 SELF_BUILT_VENDOR_BOOT_DIST 提供"},
        "vendor_boot_drop_bootargs": {
            "type": "string",
            "description": "重打包 vendor_boot 时从 DTB chosen/bootargs 删除的内核参数名（空格或逗号分隔），"
                           "如 'cgroup_disable'（整 token 匹配，foo 同时匹配 foo=...）"},
        "vendor_boot_dir": {
            "type": "string",
            "description": "组装出的 vendor_boot 镜像输出目录；缺省 ~/.worklog/vendor_boot_images（或环境变量 VENDOR_BOOT_ARCHIVE_DIR）"},
    }
    outputs = {"device_prepare_log.txt": "log"}

    def _needs_device_prep(self) -> bool:
        """是否执行冷却/锁频（老 memstress 行为 = cooldown & lock_freq）。"""
        return bool(self.cfg.get("cooldown") or self.cfg.get("lock_freq"))

    def prepare_device(self) -> dict:
        if self._needs_device_prep():
            prep.prepare_cooldown_and_lock(
                self.serial, out_dir=self.out_dir, retries=3,
                retry_sleep_s=2, stop_event=self.stop_event,
                lock_freq_percent=int(self.cfg.get("lock_freq_percent", 75)),
                cool=bool(self.cfg.get("cooldown", False)))
        return {}

    def before_nodes_applied(self, nodes) -> None:
        from exp_framework.utils.android_device import prepare_zram_nodes
        prepare_zram_nodes(self.serial, nodes)

    def after_nodes_applied(self, nodes) -> None:
        from exp_framework.utils.android_device import ensure_zram_for_nodes
        ensure_zram_for_nodes(self.serial, nodes)

    def teardown(self) -> None:
        if not self._needs_device_prep():
            return
        try:
            transport.shell_root(self.serial,
                                     prep.LOCK_FREQ_UNLOCK_CMD,
                                     timeout_s=10, check=False)
        except Exception:
            pass
        try:
            transport.shell_root(self.serial, "start lmkd",
                                     timeout_s=10, check=False)
        except Exception:
            pass

    def boot_cmdline(self, boot_params):
        return None

    def apply_boot_params(self, boot_params):
        """读回 → 不匹配则重打包 vendor_boot → fastboot 刷入 → 重启 → 回读。
        **会刷机并重启设备**；只想看当前值请用 check_boot_params。"""
        from exp_framework.platform.pixel import boot
        drop = str(self.cfg.get("vendor_boot_drop_bootargs") or "")
        drops = drop.replace(",", " ").split()
        return boot.read_params_and_repair(
            self.serial, list(boot_params),
            self.cfg.get("vendor_boot_dir"), self.cfg.get("vendor_boot_dist_dir"),
            drop_bootargs=drops)