"""trace_utils 单测：capture 的 stacktrace 开关（写入/回读校验/停止回写/
instance 路由/小 buffer 警告/gate 预检），adb 层全部 mock。"""
from __future__ import annotations

import contextlib
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from transport_helpers import bind_adb  # noqa: E402
from exp_framework.utils import trace_utils


class FakeAdb:
    """记录 _adb_root 命令；维护设备端 stacktrace/filter 状态并回显校验标记。"""

    _OPTION = re.compile(r"echo ([01]) > (\S+/options/stacktrace)")
    _FILTER = re.compile(r"printf '%s' '(?P<val>[^']*)' > (?P<path>\S+)")

    def __init__(self, fail_stacktrace=False, fail_filter=False):
        self.cmds = []
        self.options = {}
        self.filters = {}
        self.fail = fail_stacktrace
        self.fail_filter = fail_filter

    def __call__(self, serial, cmd, timeout_s=30, **kwargs):
        self.cmds.append(cmd)
        m = self._OPTION.search(cmd)
        if m:
            if self.fail:
                return "STACKTRACE_FAIL:0"
            self.options[m.group(2)] = m.group(1)
            return "STACKTRACE_OK"
        m = self._FILTER.search(cmd)
        if m:
            val, path = m.group("val"), m.group("path")
            self.filters[path] = val
            if self.fail_filter:
                return "FILTER_FAIL:0"
            return "FILTER_OK"
        return ""


class TestSetStacktrace(unittest.TestCase):
    def test_instance_write_and_verify(self):
        fake = FakeAdb()
        with mock.patch.object(trace_utils, "_adb_root", side_effect=fake):
            trace_utils.set_stacktrace("S", "pagestack", True)
        self.assertEqual(
            fake.options[
                "/sys/kernel/tracing/instances/pagestack/options/stacktrace"],
            "1")
        self.assertIn("echo 1 >", fake.cmds[0])

    def test_main_buffer_uses_root_options(self):
        fake = FakeAdb()
        with mock.patch.object(trace_utils, "_adb_root", side_effect=fake):
            trace_utils.set_stacktrace("S", None, False)
        self.assertEqual(
            fake.options["/sys/kernel/tracing/options/stacktrace"], "0")

    def test_readback_mismatch_raises(self):
        with mock.patch.object(trace_utils, "_adb_root",
                               return_value="STACKTRACE_FAIL:0"):
            with self.assertRaises(RuntimeError):
                trace_utils.set_stacktrace("S", None, True)


class TestSetEventFilter(unittest.TestCase):
    OP = "order >= 3"
    PATH = "/sys/kernel/tracing/events/kmem/mm_page_alloc/filter"

    def test_write_and_verify_instance(self):
        fake = FakeAdb()
        with mock.patch.object(trace_utils, "_adb_root", side_effect=fake):
            trace_utils.set_event_filter("S", "kmem:mm_page_alloc",
                                         "alloc3", self.OP)
        self.assertEqual(
            fake.filters[
                "/sys/kernel/tracing/instances/alloc3"
                "/events/kmem/mm_page_alloc/filter"],
            self.OP)

    def test_clear_readback_none(self):
        fake = FakeAdb()
        with mock.patch.object(trace_utils, "_adb_root", side_effect=fake):
            trace_utils.set_event_filter("S", "kmem:mm_page_alloc", None, "0")
        self.assertEqual(fake.filters[self.PATH], "0")

    def test_mismatch_raises(self):
        with mock.patch.object(trace_utils, "_adb_root",
                               side_effect=FakeAdb(fail_filter=True)):
            with self.assertRaises(RuntimeError):
                trace_utils.set_event_filter("S", "kmem:mm_page_alloc",
                                             None, self.OP)


class TestStartTraceProbe(unittest.TestCase):
    def setUp(self):
        bind_adb("S")

    CAPTURES = [
        {"name": "main", "events": ["vmscan:mm_vmscan_reclaim_pages"],
         "buffer_kb": 16384},
        {"name": "pagestack", "events": ["kmem:mm_page_alloc"],
         "stacktrace": True, "buffer_kb": 32768},
    ]

    def _start(self, captures):
        fake = FakeAdb()
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr), \
                mock.patch.object(trace_utils, "_adb_root",
                                  side_effect=fake), \
                mock.patch.object(trace_utils, "_adb_ok",
                                  return_value=True), \
                mock.patch.object(trace_utils, "_heartbeat_loop"):
            trace_utils.start_trace_probe("S", captures)
        return fake, stdout.getvalue(), stderr.getvalue()

    def test_every_capture_gets_explicit_stacktrace_value(self):
        fake, _, _ = self._start(self.CAPTURES)
        self.assertEqual(
            fake.options["/sys/kernel/tracing/options/stacktrace"], "0")
        self.assertEqual(
            fake.options[
                "/sys/kernel/tracing/instances/pagestack/options/stacktrace"],
            "1")

    def test_small_buffer_with_stacktrace_warns(self):
        _, _, err = self._start([
            {"name": "pagestack", "events": ["kmem:mm_page_alloc"],
             "stacktrace": True, "buffer_kb": 256}])
        self.assertIn("overflow", err)
        self.assertIn("pagestack", err)

    def test_event_filters_written_and_default_zero(self):
        fake, _, _ = self._start(self.CAPTURES + [
            {"name": "alloc3", "events": ["kmem:mm_page_alloc"],
             "filters": {"kmem:mm_page_alloc": "order >= 3"},
             "stacktrace": True, "buffer_kb": 65536}])
        inst = "/sys/kernel/tracing/instances/alloc3"
        self.assertEqual(
            fake.filters[f"{inst}/events/kmem/mm_page_alloc/filter"],
            "order >= 3")
        self.assertEqual(
            fake.filters[
                "/sys/kernel/tracing/events/vmscan/mm_vmscan_reclaim_pages"
                "/filter"], "0")

    def test_filter_for_unknown_event_raises(self):
        with self.assertRaises(RuntimeError):
            self._start([{"name": "alloc3",
                          "events": ["kmem:mm_page_alloc"],
                          "filters": {"vmscan:mm_vmscan_reclaim_pages":
                                      "order >= 3"}}])

    def test_filters_without_events_raises(self):
        with self.assertRaises(RuntimeError):
            self._start([{"name": "alloc3",
                          "filters": {"kmem:mm_page_alloc": "order >= 3"}}])


class TestStopTraceProbe(unittest.TestCase):
    def setUp(self):
        bind_adb("S")

    def test_resets_only_declared_stacktrace(self):
        fake = FakeAdb()
        caps = [{"name": "main", "events": ["vmscan:mm_vmscan_reclaim_pages"]},
                {"name": "pagestack", "stacktrace": True}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(trace_utils, "_adb_root",
                                  side_effect=fake), \
                mock.patch.object(trace_utils, "_adb_ok",
                                  return_value=False), \
                mock.patch.object(trace_utils.transport, "pull"), \
                mock.patch.object(trace_utils, "_stop_heartbeat"):
            trace_utils.stop_trace_probe("S", caps, Path(tmp))
        self.assertEqual(
            fake.options[
                "/sys/kernel/tracing/instances/pagestack/options/stacktrace"],
            "0")
        self.assertNotIn("/sys/kernel/tracing/options/stacktrace",
                         fake.options)

    def test_resets_declared_filters(self):
        fake = FakeAdb()
        caps = [{"name": "alloc3", "events": ["kmem:mm_page_alloc"],
                 "filters": {"kmem:mm_page_alloc": "order >= 3"}}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(trace_utils, "_adb_root",
                                  side_effect=fake), \
                mock.patch.object(trace_utils, "_adb_ok",
                                  return_value=False), \
                mock.patch.object(trace_utils.transport, "pull"), \
                mock.patch.object(trace_utils, "_stop_heartbeat"):
            trace_utils.stop_trace_probe("S", caps, Path(tmp))
        self.assertEqual(
            fake.filters[
                "/sys/kernel/tracing/instances/alloc3"
                "/events/kmem/mm_page_alloc/filter"], "0")


class TestVerify(unittest.TestCase):
    def test_stacktrace_support_row(self):
        config = {"exp_ctx": {"serial": "S"},
                  "sample_config": {"trace": {"captures": [
                      {"name": "pagestack", "stacktrace": True}]}}}
        with mock.patch.object(trace_utils, "_adb_ok", return_value=True):
            rows = trace_utils.verify(config)
        self.assertEqual(rows[0]["param"], "trace_stacktrace")
        self.assertTrue(rows[0]["ok"])

    def test_filter_support_row(self):
        config = {"exp_ctx": {"serial": "S"},
                  "sample_config": {"trace": {"captures": [
                      {"name": "alloc3", "events": ["kmem:mm_page_alloc"],
                       "filters": {"kmem:mm_page_alloc": "order >= 3"}}]}}}
        with mock.patch.object(trace_utils, "_adb_ok", return_value=True), \
                mock.patch.object(trace_utils, "_adb_root",
                                  side_effect=FakeAdb()):
            rows = trace_utils.verify(config)
        self.assertEqual(rows[-1]["param"], "trace_filters")
        self.assertTrue(rows[-1]["ok"])

    def test_no_trace_config_returns_empty(self):
        self.assertEqual(trace_utils.verify({"exp_ctx": {"serial": "S"}}), [])


if __name__ == "__main__":
    unittest.main()
