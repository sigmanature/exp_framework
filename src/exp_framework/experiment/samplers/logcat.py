"""logcat 采样器：logcat 流 + 目标包 crash 签名检测。

不由 sample_config 配置：后端解析出目标包（resolved_pkgs）即启用——它是实验行为
（检测到目标包 crash 会让实验停止），不是一项可选观测；启用状态写进 manifest。
检测到 crash → 置位 crash_event，并让 combined_stop（含全局 stop_event）停止，
主流程感知后收尾。产物: logcat_<时间>.txt、crash_signature.json
"""
from __future__ import annotations

import time

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework.transport.adb import start_logcat_stream
from exp_framework.utils.crash_signature import TargetCrashSignatureDetector


@register_sampler
class LogcatSampler(Sampler):
    name = "logcat"
    requires_os = ("android",)
    outputs = {"logcat_*.txt": "sample", "crash_signature.json": "evidence"}
    order = 90

    def __init__(self, sess):
        super().__init__(sess)
        self.handle = None

    def applies(self) -> bool:
        return bool(self.sess.resolved_pkgs)

    def start(self) -> None:
        sess = self.sess
        detector = TargetCrashSignatureDetector(
            serial=sess.serial, target_packages=list(sess.resolved_pkgs),
            window_lines=500)

        def _on_logcat_line(line: str) -> None:
            if sess.crash_event.is_set():
                return
            payload = detector.process_line(line)
            if payload is not None:
                detector.write_payload(sess.out_dir / "crash_signature.json",
                                       payload)
                sess.crash_event.set()
                sess.combined_stop.set()

        self.handle = start_logcat_stream(
            sess.serial, sess.out_dir, clear_logcat=False,
            filename=f"logcat_{time.strftime('%Y%m%d_%H%M%S')}.txt",
            line_callback=_on_logcat_line, stop_event=sess.stop_event)

    def stop(self) -> None:
        if self.handle:
            self.handle.stop()
