"""StopModel 单测：文件 token 软停、ack 等待、强杀回收、残留检查。

不碰真机：注入一个最小的 fake shell，按 StopModel 生成的命令模式应答。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import tempfile  # noqa: E402
import threading  # noqa: E402

from exp_framework.experiment.experiment import Experiment  # noqa: E402
from exp_framework.utils.stop_control import StopModel, StopSpec  # noqa: E402

TOKEN = "/data/local/tmp/stop_1"
ACK = "/data/local/tmp/done_1"
PID = "/data/local/tmp/pid_1"


class FakeDevice:
    """极简设备：文件集合 + pid 存活表，只认 StopModel 用到的命令形态。"""

    def __init__(self):
        self.files = set()
        self.pids = {"1234": True}
        self.residual = ""
        self.calls = []

    def __call__(self, cmd: str) -> str:
        self.calls.append(cmd)
        m = re.match(r"touch (\S+)$", cmd)
        if m:
            self.files.add(m.group(1))
            return ""
        m = re.match(r"\[ -e (\S+) \] && echo yes$", cmd)
        if m:
            return "yes" if m.group(1) in self.files else ""
        m = re.match(r"cat (\S+) 2>/dev/null$", cmd)
        if m:
            self.files.add(m.group(1))
            return "1234" if m.group(1) == PID else ""
        m = re.match(r"kill -0 (\d+) 2>/dev/null && echo yes$", cmd)
        if m:
            return "yes" if self.pids.get(m.group(1)) else ""
        if "kill -9" in cmd:
            self.pids = {}
            m = re.search(r"rm -f (\S+)", cmd)
            if m:
                self.files.discard(m.group(1))
            return "killed pid=1234"
        m = re.match(r"rm -f (\S+)$", cmd)
        if m:
            self.files.discard(m.group(1))
            return ""
        if cmd.startswith("ps -A"):
            return self.residual
        return ""


def model(dev: FakeDevice, **kw) -> StopModel:
    cfg = dict(token=TOKEN, ack=ACK, pidfile=PID,
               residual_cmd="ps -A | grep '[d]evice_cycle_runner'",
               grace_s=0.2, poll_s=0.01)
    cfg.update(kw)
    return StopModel("SERIAL", StopSpec(**cfg), shell=dev, log=lambda *_: None)


class StopModelTest(unittest.TestCase):
    def test_request_is_idempotent(self):
        dev = FakeDevice()
        m = model(dev)
        m.request()
        m.request()
        self.assertIn(TOKEN, dev.files)

    def test_wait_ack_sees_done_file(self):
        dev = FakeDevice()
        m = model(dev)
        dev.files.add(ACK)
        self.assertTrue(m.wait_ack())
        self.assertFalse(any("kill" in c for c in dev.calls))

    def test_wait_ack_times_out_without_done(self):
        dev = FakeDevice()
        m = model(dev)
        self.assertFalse(m.wait_ack(grace_s=0.05))

    def test_ack_present_falls_back_to_pid_gone(self):
        dev = FakeDevice()
        m = model(dev, ack=None)
        self.assertFalse(m.ack_present())
        dev.pids = {}
        self.assertTrue(m.ack_present())

    def test_cleanup_kills_when_no_ack(self):
        dev = FakeDevice()
        m = model(dev)
        m.cleanup(grace_s=0.05)
        self.assertFalse(dev.pids)
        self.assertNotIn(TOKEN, dev.files)

    def test_cleanup_does_not_kill_when_ack(self):
        dev = FakeDevice()
        m = model(dev)
        dev.files.add(ACK)
        m.cleanup(grace_s=0.05)
        self.assertTrue(dev.pids)
        self.assertNotIn(TOKEN, dev.files)

    def test_residuals_reports_first_line(self):
        dev = FakeDevice()
        dev.residual = "1234 /data/local/tmp/device_cycle_runner.sh\n"
        self.assertEqual(model(dev).residuals(),
                         ["1234 /data/local/tmp/device_cycle_runner.sh"])

    def test_reclaim_after_forces_kill(self):
        dev = FakeDevice()
        model(dev).reclaim_after(grace_s=0.05)
        self.assertFalse(dev.pids)
        self.assertNotIn(TOKEN, dev.files)


class _Dummy(Experiment):
    name = "dummy"

    def prepare(self):
        return {}

    def run(self):
        return {}


class BackendDelegationTest(unittest.TestCase):
    """Experiment 基类默认把 stop_device/cleanup/residuals 委托给 stop_model。"""

    def _backend(self, dev):
        b = _Dummy({}, {}, "SERIAL", Path(tempfile.mkdtemp()),
                   threading.Event())
        b.stop_model = model(dev)
        return b

    def test_stop_device_touches_token(self):
        dev = FakeDevice()
        self._backend(dev).stop_device()
        self.assertIn(TOKEN, dev.files)

    def test_cleanup_respects_ack(self):
        dev = FakeDevice()
        dev.files.add(ACK)
        self._backend(dev).cleanup()
        self.assertTrue(dev.pids)

    def test_device_residuals_delegates(self):
        dev = FakeDevice()
        dev.residual = "999 device_cycle_runner.sh\n"
        self.assertEqual(self._backend(dev).device_residuals("SERIAL"),
                         ["999 device_cycle_runner.sh"])

    def test_no_model_is_noop(self):
        b = _Dummy({}, {}, "SERIAL", Path(tempfile.mkdtemp()),
                   threading.Event())
        self.assertIsNone(b.stop_model)
        b.stop_device()
        b.cleanup()
        self.assertEqual(b.device_residuals("SERIAL"), [])


if __name__ == "__main__":
    unittest.main()
