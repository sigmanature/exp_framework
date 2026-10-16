"""周期引擎的透明度：读不到的源要报告，不能只留一个空单元格 CSV。
以及 runner 把“实际启动的采样器 / crash 检测状态”写进 manifest。"""
from __future__ import annotations

import csv
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.utils.cycle_sample import _parse_raw_to_csv  # noqa: E402

KV = {"name": "vmstat", "kind": "read", "parse": "kv", "keys": ["a", "b"], "cols": None, "out": "vmstat_samples.csv"}
ROWS = {"name": "buddyinfo", "kind": "read", "parse": "rows", "label_keys": ["Node", "zone"], "out": "buddyinfo_samples.csv"}


class ParseWarningsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def read(self, name):
        with (self.tmp / name).open() as f:
            return list(csv.DictReader(f))

    def test_no_samples_is_reported_and_no_csv_left_behind(self):
        (self.tmp / "vmstat_samples.csv").write_text("stale")
        w = []
        self.assertEqual(_parse_raw_to_csv("", KV, self.tmp / "vmstat_samples.csv", w), 0)
        self.assertFalse((self.tmp / "vmstat_samples.csv").exists())
        self.assertEqual(len(w), 1)
        self.assertIn("vmstat", w[0])
        self.assertIn("没有产生任何样本", w[0])

    def test_all_empty_blocks_are_reported_with_counts(self):
        raw = "TS 1\nTS 2\nTS 3\n"                       # 三次采样，内容全空（如权限被拒）
        w = []
        n = _parse_raw_to_csv(raw, KV, self.tmp / "vmstat_samples.csv", w)
        self.assertEqual(n, 3)
        self.assertEqual(len(w), 1)
        self.assertIn("3/3 个样本没有任何有效数据", w[0])

    def test_partial_empty_blocks_counted(self):
        raw = "TS 1\na 5\nb 6\nTS 2\nTS 3\na 7\nb 8\n"
        w = []
        _parse_raw_to_csv(raw, KV, self.tmp / "vmstat_samples.csv", w)
        self.assertIn("1/3", w[0])
        rows = self.read("vmstat_samples.csv")
        self.assertEqual([r["a"] for r in rows], ["5", "", "7"])

    def test_healthy_source_has_no_warning(self):
        w = []
        _parse_raw_to_csv("TS 1\na 1\nb 2\nTS 2\na 3\nb 4\n", KV, self.tmp / "vmstat_samples.csv", w)
        self.assertEqual(w, [])

    def test_columns_survive_an_empty_first_sample(self):
        """旧实现用第一个样本定列：首个读失败 → 整个 CSV 只剩 host_ts。"""
        raw = "TS 1\nTS 2\nNode 0, zone Normal 1 2 3\nTS 3\nNode 0, zone Normal 4 5 6\n"
        w = []
        _parse_raw_to_csv(raw, ROWS, self.tmp / "buddyinfo_samples.csv", w)
        rows = self.read("buddyinfo_samples.csv")
        self.assertGreater(len(rows[0]), 1, rows[0])
        self.assertEqual(len(rows), 3)
        self.assertIn("1/3", w[0])

    def test_warnings_param_is_optional(self):
        self.assertEqual(_parse_raw_to_csv("", KV, self.tmp / "x.csv"), 0)


if __name__ == "__main__":
    unittest.main()


class IntegerKeysTest(unittest.TestCase):
    """真机 1A 暴露：cpufreq 的 keys 是整数 0..7，而 kv 解析出来的键是字符串，
    `kv.get(0)` 永远取不到 → CSV 整列为空（旧代码就有，因 cpufreq 默认关闭没人发现）。"""

    def test_integer_keys_match_string_keys_from_the_device(self):
        import shutil
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        p = {"name": "cpufreq", "kind": "files", "parse": "kv", "keys": [0, 1, 2],
             "cols": ["freq_cpu0", "freq_cpu1", "freq_cpu2"], "out": "cpufreq_samples.csv"}
        raw = "TS 100\n0 1197000\n1 574000\n2 910000\nTS 101\n0 1100000\n1 600000\n2 920000\n"
        w = []
        n = _parse_raw_to_csv(raw, p, tmp / "cpufreq_samples.csv", w)
        self.assertEqual(n, 2)
        self.assertEqual(w, [], "读到了数据就不该告警")
        rows = list(csv.DictReader((tmp / "cpufreq_samples.csv").open()))
        self.assertEqual([r["freq_cpu0"] for r in rows], ["1197000", "1100000"])
        self.assertEqual([r["freq_cpu2"] for r in rows], ["910000", "920000"])

    def test_integer_keys_without_cols_use_stringified_names(self):
        import shutil
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        p = {"name": "x", "kind": "files", "parse": "kv", "keys": [0, 1], "cols": None, "out": "x.csv"}
        _parse_raw_to_csv("TS 1\n0 5\n1 6\n", p, tmp / "x.csv", [])
        rows = list(csv.DictReader((tmp / "x.csv").open()))
        self.assertEqual(rows, [{"host_ts": "1", "0": "5", "1": "6"}])
