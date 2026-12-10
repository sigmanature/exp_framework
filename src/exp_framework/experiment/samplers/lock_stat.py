"""lock_stat 采样器：/proc/lock_stat 起止快照 + 差分。

config: sample_config.lock_stat = {enabled: bool}（默认关）
产物: lock_stat_start.txt / lock_stat_end.txt / lock_stat_delta.txt
"""
from __future__ import annotations

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework import transport
from exp_framework.utils.errors import safe_call
from exp_framework.utils.lockstat_utils import (capture_lock_stat,
                                                lock_stat_delta, read_lock_stat)


@register_sampler
class LockStatSampler(Sampler):
    description = "/proc/lock_stat 起止快照 + 差分（锁竞争统计；默认关）"
    name = config_key = "lock_stat"
    outputs = {"lock_stat_start.txt": "sample", "lock_stat_end.txt": "sample", "lock_stat_delta.txt": "result"}
    order = 40

    def __init__(self, sess):
        super().__init__(sess)
        self.start_text = ""

    def start(self) -> None:
        serial, out_dir = self.sess.serial, self.sess.out_dir
        safe_call("lock_stat enable", transport.shell_root, serial,
                  "echo 1 > /proc/sys/kernel/lock_stat", timeout_s=15,
                  check=False, errors=self.sess.errors)
        probe = read_lock_stat(serial)
        if not probe.strip():
            raise RuntimeError("lock_stat enabled but /proc/lock_stat is empty "
                               "(not readable even as root)")
        self.start_text = capture_lock_stat(serial, out_dir / "lock_stat_start.txt")

    def stop(self) -> None:
        if not self.start_text:
            return
        out_dir = self.sess.out_dir
        end_text = capture_lock_stat(self.sess.serial,
                                     out_dir / "lock_stat_end.txt")
        delta_text = lock_stat_delta(self.start_text, end_text)
        (out_dir / "lock_stat_delta.txt").write_text(delta_text + "\n",
                                                     encoding="utf-8")
