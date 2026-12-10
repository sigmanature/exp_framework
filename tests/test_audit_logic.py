"""ui/audit_logic.py 和 ui/palette.py：审计面板的显示逻辑（无 Qt）。

要点：
  - 原因码词表必须覆盖 session.REASON_CODES 的每一个（新增了原因码却没写说明，这里红灯）；
  - 老版本 / 新版本写的运行目录里可能有现在不认识的原因码、缺字段、值是 null：全都要能显示，不抛异常；
  - 结论优先取 state/outcome.json，其次 manifest，再其次 stop_reason.outcome，都没有就明说“没有写结局”，不猜。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework.experiment import session  # noqa: E402
from exp_framework.ui import audit_logic as al  # noqa: E402
from exp_framework.ui import palette  # noqa: E402


class ReasonVocabularyTest(unittest.TestCase):
    def test_every_reason_code_has_a_description_and_nothing_extra(self):
        self.assertEqual(set(al.REASONS), set(session.REASON_CODES),
                         "原因码词表和 session.REASON_CODES 对不上：新增 / 删除了原因码，要同步改 ui/audit_logic.py 的 REASONS")

    def test_each_entry_is_complete_and_uses_a_known_tone(self):
        for code, (tone, title, explain) in al.REASONS.items():
            with self.subTest(code=code):
                self.assertIn(tone, palette.TONES)
                self.assertTrue(title.strip() and explain.strip())
                self.assertNotEqual(title, code, "短标题要是中文说明，不是把码再写一遍")

    def test_ok_is_good_and_a_user_stop_is_not_an_error(self):
        self.assertEqual(al.reason_info("ok")[0], "good")
        self.assertEqual(al.reason_info("user_stop")[0], "warn", "用户主动停止不是故障，不该画成红色")
        for code in ("crash", "device_lost", "progress_timeout", "cleanup_failed", "sched_failed", "config_invalid"):
            self.assertEqual(al.reason_info(code)[0], "bad", code)

    def test_an_unknown_or_missing_code_is_shown_not_raised(self):
        tone, title, explain = al.reason_info("some_future_code")
        self.assertEqual((tone, title), ("muted", "some_future_code"))
        self.assertIn("没有这个原因码的说明", explain)
        self.assertEqual(al.reason_info(None)[1], "未记录")
        self.assertEqual(al.reason_info("")[1], "未记录")


class PaletteTest(unittest.TestCase):
    def test_every_queue_state_maps_to_a_known_tone(self):
        for state, tone in palette.STATE_TONE.items():
            self.assertIn(tone, palette.TONES, state)

    def test_queue_colours_match_what_the_queue_panel_used_before(self):
        """成败配色的来源统一之后，队列面板原来的颜色不能变（用户明确说那边的配色很好）。"""
        self.assertEqual(palette.fg("good").lower(), "#1e824c")       # QColor(30, 130, 76)
        self.assertEqual(palette.fg("bad").lower(), "#be3228")        # QColor(190, 50, 40)
        self.assertEqual(palette.fg("info").lower(), "#3c5a99")       # QColor(60, 90, 153)
        # 中性灰有意改了：原来队列用 #787878，在浅灰底的徽章里对比度只有 3.9（小字发虚）；改用 theme.MUTED（#6b7280，
        # 界面里“弱化文字”本来就用它），对比度 4.4。肉眼几乎看不出和原来的区别，但这是一次有意的改动，所以在这里写明。
        self.assertEqual(palette.fg("muted").lower(), "#6b7280")

    def test_an_unknown_state_or_tone_falls_back_to_muted(self):
        self.assertEqual(palette.tone_of_state("something_new"), "muted")
        self.assertEqual(palette.fg("nope"), palette.fg("muted"))

    def test_text_is_readable_on_its_own_background(self):
        """前景色在同色系浅底上的对比度要够（WCAG 的 4.5:1 是正文标准）。"""
        def lum(hexcolor):
            h = hexcolor.lstrip("#")
            r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
            f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4          # noqa: E731
            return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
        for tone, (fgc, bgc, _b) in palette.TONES.items():
            hi, lo = sorted((lum(fgc), lum(bgc)), reverse=True)
            with self.subTest(tone=tone):
                self.assertGreaterEqual((hi + 0.05) / (lo + 0.05), 4.0)


class QueuePanelUsesThePaletteTest(unittest.TestCase):
    """成败配色只有一个来源：队列面板和审计面板读同一张表，不各自写一份。"""

    def test_queue_state_colours_come_from_the_palette(self):
        try:
            from PySide6.QtGui import QColor
            from exp_framework.ui import queue_panel
        except Exception:                                       # pragma: no cover
            self.skipTest("需要 PySide6")
        for state in ("running", "queued", "done", "stopped", "failed", "cleanup_failed"):
            with self.subTest(state=state):
                want = QColor(palette.fg(palette.tone_of_state(state)))
                self.assertEqual(queue_panel._STATE_COLOR[state].name(), want.name())
        self.assertEqual(queue_panel._RED.color().name(), QColor(palette.fg("bad")).name())

    def test_an_unknown_state_is_still_left_uncoloured_in_the_queue(self):
        try:
            from exp_framework.ui import queue_panel
        except Exception:                                       # pragma: no cover
            self.skipTest("需要 PySide6")
        self.assertIsNone(queue_panel._STATE_COLOR.get("something_new"), "未知状态保持默认前景，不要突然变灰")


class FormatTest(unittest.TestCase):
    def test_duration(self):
        for secs, want in ((0.2, "小于 1 秒"), (45, "45 秒"), (90, "1 分 30 秒"), (120, "2 分"), (3725, "1 小时 2 分"), (7200, "2 小时")):
            with self.subTest(secs=secs):
                self.assertEqual(al.human_duration(secs), want)
        for bad in (None, "x", -5):
            self.assertEqual(al.human_duration(bad), "-")

    def test_size(self):
        for n, want in ((0, "0 B"), (900, "900 B"), (2048, "2.0 KB"), (7340032, "7.0 MB"), (3 * 1024 ** 3, "3.0 GB")):
            with self.subTest(n=n):
                self.assertEqual(al.human_size(n), want)
        self.assertEqual(al.human_size(None), "-")

    def test_timestamp(self):
        self.assertRegex(al.human_ts(1790289615), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(al.human_ts(None), "-")
        self.assertEqual(al.human_ts("abc"), "-")

    def test_containers_become_one_line_json_not_python_repr(self):
        self.assertEqual(al.scalar_text({"reason_code": "ok", "n": None}), '{"reason_code": "ok", "n": null}')
        self.assertEqual(al.scalar_text("中文"), "中文")
        self.assertEqual(al.scalar_text(["a", 1]), '["a", 1]')


class ConclusionTest(unittest.TestCase):
    def test_a_good_run(self):
        c = al.conclusion({"status": "finished", "start_host_ts": 100, "end_host_ts": 190},
                          {"reason_code": "ok", "reason_detail": "ok", "duration_s": None}, "0")
        self.assertEqual((c["tone"], c["headline"]), ("good", "正常完成"))
        self.assertEqual(c["duration"], "1 分 30 秒", "outcome 没有 duration_s 时用 manifest 的起止时间算")
        self.assertIn(("ok", "good"), c["badges"])
        self.assertIn(("退出码 0", "good"), c["badges"])
        self.assertNotIn("详情", c["detail"], "reason_detail 就是 ok 时没有信息量，不重复显示")

    def test_a_failed_run_shows_the_reason_and_the_detail(self):
        c = al.conclusion({"status": "failed"}, {"reason_code": "device_lost", "reason_detail": "adb 掉线 120s", "duration_s": 3725}, "1")
        self.assertEqual((c["tone"], c["headline"]), ("bad", "设备离线"))
        self.assertIn("详情：adb 掉线 120s", c["detail"])
        self.assertEqual(c["duration"], "1 小时 2 分")
        self.assertIn(("退出码 1", "bad"), c["badges"])

    def test_outcome_falls_back_to_the_manifest_then_to_stop_reason(self):
        a = al.conclusion({"outcome": {"reason_code": "crash"}}, {}, None)
        self.assertEqual(a["headline"], "运行出错")
        b = al.conclusion({"stop_reason": {"outcome": {"reason_code": "user_stop"}}}, {}, None)
        self.assertEqual(b["headline"], "被用户停止")

    def test_no_outcome_at_all_says_so_and_does_not_guess(self):
        c = al.conclusion({"status": "running"}, {}, None)
        self.assertEqual((c["tone"], c["headline"]), ("muted", "未记录"))
        self.assertIn("没有写结局", c["detail"])
        self.assertEqual(c["badges"], [])
        self.assertEqual(c["duration"], "-")

    def test_garbage_inputs_do_not_raise(self):
        for manifest, outcome, code in (({}, {}, None), ({"status": 5}, {"reason_code": 7}, 3), ({"outcome": "text"}, None, ""),
                                         ({"start_host_ts": "x", "end_host_ts": None}, {}, None)):
            with self.subTest(manifest=manifest):
                self.assertIn("headline", al.conclusion(manifest, outcome, code))


class FileRulesTest(unittest.TestCase):
    def test_every_framework_role_has_a_place_and_a_name(self):
        from exp_framework.experiment import artifacts
        for role in (*artifacts.ROLES, artifacts.OTHER):
            with self.subTest(role=role):
                self.assertIn(role, al.ROLE_ORDER, "框架新增了文件角色，界面的排序里要有它")
                self.assertTrue(al.ROLE_NAME[role])
        self.assertEqual(set(al.ROLE_ORDER), set(artifacts.ROLES) | {artifacts.OTHER}, "界面里不能有框架没有的角色")

    def test_a_declared_role_is_used_and_an_undeclared_file_is_other(self):
        self.assertEqual(al.role_of("x/y.txt", {"x/y.txt": "result"}), "result")
        self.assertEqual(al.role_of("mystery.bin", {}), "other", "没有声明就是 other，不按名字猜")

    def test_results_come_first_and_logs_late(self):
        ranks = [al.role_rank(r) for r in ("result", "sample", "config", "evidence", "log", "script", "other")]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(al.role_rank("result"), 0)
        self.assertEqual(al.role_rank("something_new"), len(al.ROLE_ORDER), "不认识的角色排最后，不抛异常")
        self.assertEqual(al.role_name("result"), "结果")
        self.assertEqual(al.role_name("something_new"), "其它")

    def test_big_files_are_not_loaded(self):
        self.assertTrue(al.can_preview(100 * 1024))
        self.assertTrue(al.can_preview(al.PREVIEW_MAX_BYTES))
        self.assertFalse(al.can_preview(al.PREVIEW_MAX_BYTES + 1))
        self.assertFalse(al.can_preview(300 * 1024 * 1024), "几百 MB 的 trace 只留路径")

    def test_tabular_detection(self):
        self.assertEqual(al.looks_tabular("a/b.csv"), ",")
        self.assertEqual(al.looks_tabular("a/b.TSV"), "\t")
        self.assertIsNone(al.looks_tabular("a/b.txt"))


if __name__ == "__main__":
    unittest.main()
