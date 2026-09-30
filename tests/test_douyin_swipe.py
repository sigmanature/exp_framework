"""douyin_swipe 后端单测：配置解析/包预检/压源编排（adb、网络、swipe 全 mock）。"""
from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.backend  # noqa: F401  (register side effect)
from exp_framework.backend import douyin_swipe as ds
from exp_framework.experiment.experiment import REGISTRY, create_experiment


class FakeRoot:
    """记录 adb_shell_root 命令，默认全部返回空。"""

    def __init__(self):
        self.cmds = []

    def __call__(self, serial, cmd, timeout_s=30, check=False, **kwargs):
        self.cmds.append(cmd)
        return ""


class DouyinSwipeTest(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(self.enterContext(
            __import__("tempfile").TemporaryDirectory()))
        self.stop = threading.Event()
        self.exp = create_experiment("douyin_swipe", {}, {}, "S",
                                     self.tmp, self.stop)

    def _prepare(self, cfg, installed_douyin="package:com.ss.android.ugc.aweme"):
        self.exp.backend_config = cfg
        with mock.patch.object(ds.adb_utils, "adb_shell",
                               return_value=installed_douyin):
            return self.exp.prepare()

    def test_registered(self):
        self.assertIn("douyin_swipe", REGISTRY)

    def test_prepare_defaults_no_background(self):
        meta = self._prepare({})["douyin_swipe"]
        self.assertEqual(meta["duration_s"], 180)
        self.assertEqual(meta["background_packages"], [])
        self.assertEqual(meta["background_components"], {})

    def test_prepare_missing_douyin_raises(self):
        with self.assertRaises(RuntimeError):
            self._prepare({}, installed_douyin="package:other.app")

    def test_prepare_missing_background_raises(self):
        with mock.patch.object(ds, "validate_packages", return_value=[]):
            with self.assertRaises(RuntimeError):
                self._prepare({"background_packages": ["com.x.missing"]})

    def test_prepare_resolves_background(self):
        with mock.patch.object(ds, "validate_packages",
                               return_value=["com.x.app"]), \
                mock.patch.object(ds, "resolve_activity",
                                  return_value="com.x.app/.Main"):
            meta = self._prepare({"duration_s": 300,
                                  "background_packages": ["com.x.app"]})
        self.assertEqual(meta["douyin_swipe"]["duration_s"], 300)
        self.assertEqual(meta["douyin_swipe"]["background_components"],
                         {"com.x.app": "com.x.app/.Main"})

    def _run(self, cfg, swipe_effect=None):
        self.exp.backend_config = cfg
        fake_root = FakeRoot()
        network_calls = []
        swiped = []

        def fake_swipe(serial, *args):
            swiped.append(args)
            if swipe_effect:
                swipe_effect()

        with mock.patch.object(ds.adb_utils, "adb_shell",
                               return_value="package:com.ss.android.ugc.aweme"), \
                mock.patch.object(ds.adb_utils, "adb_shell_root",
                                  side_effect=fake_root), \
                mock.patch.object(ds, "set_network",
                                  side_effect=lambda s, enabled: network_calls.append(enabled)), \
                mock.patch.object(ds, "sleep_interruptible"), \
                mock.patch.object(ds, "_swipe", side_effect=fake_swipe), \
                mock.patch.object(ds, "validate_packages",
                                  return_value=["com.x.app"]), \
                mock.patch.object(ds, "resolve_activity",
                                  return_value="com.x.app/.Main"):
            self.exp.prepare()
            meta = self.exp.run()["douyin_swipe"]
        return fake_root, network_calls, swiped, meta

    def test_run_zero_duration_starts_and_stops_cleanly(self):
        fake_root, network_calls, swiped, meta = self._run({"duration_s": 0})
        self.assertEqual(network_calls, [True, False])
        self.assertIn("am force-stop com.ss.android.ugc.aweme", fake_root.cmds)
        self.assertIn("am start -n com.ss.android.ugc.aweme/.splash.SplashActivity",
                      fake_root.cmds)
        self.assertEqual(meta["swipes"], 0)
        self.assertEqual(swiped, [])

    def test_run_swipes_once_then_stop(self):
        fake_root, network_calls, swiped, meta = self._run(
            {"duration_s": 60}, swipe_effect=self.stop.set)
        self.assertEqual(len(swiped), 1)
        self.assertEqual(meta["swipes"], 1)
        self.assertEqual(network_calls, [True, False])

    def test_run_resident_start_revive_and_force_stop(self):
        fake_root, _, _, meta = self._run(
            {"duration_s": 60, "background_packages": ["com.x.app"]},
            swipe_effect=self.stop.set)
        self.assertEqual(meta["background_packages"], ["com.x.app"])
        self.assertIn("am start -n com.x.app/.Main", fake_root.cmds)
        self.assertIn("am force-stop com.x.app", fake_root.cmds)
        self.assertIn("pidof com.x.app", fake_root.cmds)

    def test_meta_written_and_residuals(self):
        self._run({"duration_s": 0})
        meta_file = self.tmp / "douyin_swipe" / "douyin_swipe_meta.json"
        self.assertTrue(meta_file.exists())
        self.assertIn("swipes", json.loads(meta_file.read_text()))
        with mock.patch.object(ds.adb_utils, "adb_shell_root",
                               return_value="1234\n"):
            problems = self.exp.device_residuals("S")
        self.assertTrue(any("残留" in p for p in problems))

    def test_progress_probe(self):
        self.exp._swipes = 7
        self.assertEqual(self.exp.progress(), (7, "swipes=7"))


if __name__ == "__main__":
    unittest.main()
