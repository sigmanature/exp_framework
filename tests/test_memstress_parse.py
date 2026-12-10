"""memstress 解析：lmkd/am_kill kill 事件、oom_score_adj 分布、启动统计。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework.backend.memstress_parse import (  # noqa: E402
    analyze_run_dir,
    parse_kills,
    parse_launch_types,
    summarize,
    write_lmkd_summary,
)

LMKD_LOW = (
    "12-03 13:03:03.869   468   468 I lowmemorykiller: Kill 'com.android.keychain' "
    "(3272), uid 1000, oom_score_adj 975 to free 104876kB rss, 49772kB anon rss, "
    "1812kB swap, 0kB dmabuf_pss, 0kB dmabuf_rss; reason: low watermark is breached"
)
LMKD_MID = (
    "12-03 13:05:14.315   468   468 I lowmemorykiller: Kill 'com.example.app' "
    "(4012), uid 10123, oom_score_adj 905 to free 2048kB rss, 1024kB anon rss, "
    "0kB swap, 0kB dmabuf_pss, 0kB dmabuf_rss; reason: min watermark is breached"
)
LMKD_HIGH = (
    "12-03 13:06:00.000   468   468 I lowmemorykiller: Kill 'com.example.svc' "
    "(4013), uid 10124, oom_score_adj 880 to free 512kB rss, 256kB anon rss, "
    "0kB swap, 0kB dmabuf_pss, 0kB dmabuf_rss; reason: low watermark is breached"
)
AM_ROUTINE = (
    "12-03 13:03:05.382  1604  2511 I am_kill : [0,7348,com.google.webview:"
    "sandboxed_process0,101,isolated not needed,0]"
)
AM_SELF = (
    "12-03 13:04:00.000  1604  2511 I am_kill : [0,7400,com.example.app,900,"
    "stop com.example.app due to from process:21867,1200]"
)
AM_PRESSURE = (
    "12-03 13:04:30.000  1604  2511 I am_kill : [0,7401,com.example.bg,950,"
    "low memory,4096]"
)


class ParseKillsTest(unittest.TestCase):
    def test_lmkd_fields_and_bands(self):
        events = parse_kills("\n".join([LMKD_LOW, LMKD_MID, LMKD_HIGH]))
        self.assertEqual(len(events), 3)
        first = events[0]
        self.assertEqual(first.source, "lmkd")
        self.assertEqual(first.process, "com.android.keychain")
        self.assertEqual(first.pid, 3272)
        self.assertEqual(first.adj, 975)
        self.assertEqual(first.rss_kb, 104876)
        self.assertEqual(first.anon_kb, 49772)
        self.assertEqual(first.swap_kb, 1812)
        self.assertEqual(first.kind, "pressure")
        self.assertEqual(first.ts, "12-03 13:03:03.869")
        self.assertEqual([e.band for e in events], ["951–980", "901–920", "≤900"])

    def test_am_kill_classification(self):
        events = parse_kills("\n".join([AM_ROUTINE, AM_SELF, AM_PRESSURE]))
        self.assertEqual([e.kind for e in events],
                         ["routine", "self_inflicted", "pressure"])
        self.assertEqual(events[2].adj, 950)
        self.assertEqual(events[2].rss_kb, 4096)
        self.assertEqual(events[2].anon_kb, -1)

    def test_non_kill_lines_are_ignored(self):
        text = ("12-03 13:03:27.919   468   474 W lowmemorykiller: Failed to open "
                "/proc/11580/task; errno=2\n" + LMKD_LOW + "\nordinary log line")
        self.assertEqual(len(parse_kills(text)), 1)


class SummarizeTest(unittest.TestCase):
    def test_lmkd_bands_and_share(self):
        summary = summarize(parse_kills("\n".join([LMKD_LOW, LMKD_MID, LMKD_HIGH])))
        lmkd = summary["lmkd"]
        self.assertEqual(lmkd["total"], 3)
        self.assertEqual([b["count"] for b in lmkd["adj_bands"]], [1, 1, 0, 1, 0])
        self.assertAlmostEqual(lmkd["adj_bands"][0]["share_pct"], 33.33, places=2)
        self.assertEqual(lmkd["adj_min"], 880)
        self.assertEqual(lmkd["adj_max"], 975)
        self.assertEqual(lmkd["by_kind"], {"pressure": 3})
        self.assertEqual(lmkd["rss_total_mb"], round((104876 + 2048 + 512) / 1024.0, 2))

    def test_am_kill_pressure_subset(self):
        summary = summarize(parse_kills("\n".join([AM_ROUTINE, AM_SELF, AM_PRESSURE])))
        am = summary["am_kill"]
        self.assertEqual(am["total"], 3)
        self.assertEqual(am["pressure_kill_count"], 1)
        self.assertEqual(am["pressure_rss_total_mb"], 4.0)
        self.assertEqual(am["by_kind"]["routine"], 1)
        self.assertEqual(am["by_kind"]["self_inflicted"], 1)

    def test_sources_are_not_mixed(self):
        summary = summarize(parse_kills("\n".join([LMKD_LOW, AM_PRESSURE])))
        self.assertEqual(summary["lmkd"]["total"], 1)
        self.assertEqual(summary["am_kill"]["total"], 1)


class WriteOutputsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_memstress_parse_"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def test_write_summary_and_tsv(self):
        raw = self.tmp / "lmkd_raw.txt"
        raw.write_text("\n".join([LMKD_LOW, LMKD_MID, AM_ROUTINE]) + "\n",
                       encoding="utf-8")
        out = self.tmp / "memstress"
        summary = write_lmkd_summary(raw, out)
        self.assertEqual(summary["lmkd"]["total"], 2)
        self.assertEqual(summary["am_kill"]["total"], 1)
        self.assertTrue((out / "lmkd_summary.json").exists())
        lines = (out / "lmkd_kills.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 4)   # header + 3 events
        self.assertEqual(lines[0].split("\t")[0], "source")

    def test_analyze_run_dir_keeps_raw_and_parsed(self):
        run_dir = self.tmp / "run"
        run_dir.mkdir()
        (run_dir / "logcat_1.txt").write_text(
            "ordinary line\n" + LMKD_LOW + "\n" + AM_PRESSURE + "\n",
            encoding="utf-8")
        summary = analyze_run_dir(run_dir)
        self.assertEqual(summary["lmkd"]["total"], 1)
        self.assertEqual(summary["am_kill"]["pressure_kill_count"], 1)
        raw = (run_dir / "memstress" / "lmkd_raw.txt").read_text(encoding="utf-8")
        self.assertNotIn("ordinary line", raw)
        self.assertIn("lowmemorykiller", raw)
        saved = json.loads(
            (run_dir / "memstress" / "lmkd_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["lmkd"]["total"], 1)


class LaunchTypesTest(unittest.TestCase):
    def test_cold_hot_and_keep_alive(self):
        tmp = Path(tempfile.mkdtemp(prefix="expf_launch_"))
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        path = tmp / "launch_types.tsv"
        path.write_text(
            "1\t0\tcom.a:cold\tcold\t10.0\t1.0\t100\n"
            "1\t1\tcom.b:cold\tcold\t20.0\t2.0\t200\n"
            "2\t0\tcom.a:cold\thot\t30.0\t1.5\t150\n"
            "2\t1\tcom.b:cold\tcold\t40.0\t3.0\t300\n",
            encoding="utf-8")
        stats = parse_launch_types(path)
        self.assertEqual(stats["cold"]["count"], 2)
        self.assertEqual(stats["hot"]["count"], 1)
        self.assertEqual(stats["keep_alive"], 0.5)
        self.assertEqual(stats["cold"]["first_frame_p50_ms"], 200)


if __name__ == "__main__":
    unittest.main()
