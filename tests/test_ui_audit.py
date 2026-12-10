"""审计面板（ui/audit_panel.py）：结论一眼可见、每件事只出现一次、标签不被截断、大文件不加载。

以前这个面板一个测试都没有，所以截断的标签、扁平的小字、埋在 repr 里的结论都没有东西拦着。
运行目录用代码构造（尽量贴近真实产物的结构：state/outcome.json、artifacts.json、run_manifest.json）。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except Exception:                                        # pragma: no cover
    HAVE_QT = False


def write(root: Path, rel: str, content="x") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, (dict, list)):
        p.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    elif isinstance(content, bytes):
        p.write_bytes(content)
    else:
        p.write_text(content, encoding="utf-8")
    return p


def make_run(root: Path, *, reason="ok", detail="ok", exit_code="0", lock=None, with_artifacts=True, outcome=True) -> Path:
    manifest = {"status": "finished", "samples": 12, "sample_errors": 0, "start_host_ts": 1790289000, "end_host_ts": 1790289090,
                "config": {"backend": {"name": "idle"}, "exp_ctx": {"exp_name": "hello", "platform": "linux", "serial": "local"},
                           "interval_s": 2, "sysctl_nodes": [], "boot_params": []},
                "sample_config": {"vmstat": {}, "buddyinfo": {}, "enabled": True}}
    if lock is not None:
        manifest["exp_lock"] = lock
    write(root, "run_manifest.json", manifest)
    if outcome:
        write(root, "state/outcome.json", {"reason_code": reason, "reason_detail": detail, "duration_s": None, "progress_last": {}})
        write(root, "state/stop_reason.json", {"triggered_by": reason, "detail": detail, "ts": 1790289090,
                                               "outcome": {"reason_code": reason, "reason_detail": detail}})
    write(root, "state/exit_code", exit_code)
    write(root, "runner.log", "line1\nline2\n")
    write(root, "vmstat_derived.csv", "key,start,end,delta\nnr_free_pages,100,90,-10\npgscan_direct,5,50,45\n")
    write(root, "vmstat_samples.csv", "ts,nr_free_pages\n1,100\n2,95\n")
    write(root, "round_1/trace_capture.txt", b"\x00\x01\x02" * 10)
    if with_artifacts:
        write(root, "artifacts.json", {"version": 1, "files": [
            {"path": "vmstat_derived.csv", "size": 60, "kind": "csv", "role": "result"},
            {"path": "vmstat_samples.csv", "size": 30, "kind": "csv", "role": "sample"},
            {"path": "round_1/trace_capture.txt", "size": 30, "kind": "text", "role": "sample"},
            {"path": "runner.log", "size": 12, "kind": "text", "role": "log"},
            {"path": "run_manifest.json", "size": 400, "kind": "json", "role": "config"}]})
    return root


@unittest.skipUnless(HAVE_QT, "需要 PySide6")
class AuditPanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_audit_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        from exp_framework.ui.audit_panel import AuditPanel
        self.panel = AuditPanel()
        self.addCleanup(self.panel.deleteLater)

    def load(self, **kw) -> Path:
        run = make_run(self.tmp / "run_20261101_100000", **kw)
        self.panel.load_run(str(run))
        return run

    def rows(self):
        """树展平成 [(顶层标题, 标签, 内容)]；顶层标题自己那一行的标签是 None。"""
        out = []
        tree = self.panel.info_tree
        for i in range(tree.topLevelItemCount()):
            g = tree.topLevelItem(i)
            out.append((g.text(0), None, None))
            for j in range(g.childCount()):
                c = g.child(j)
                out.append((g.text(0), c.text(0), c.text(1)))
        return out

    def all_labels(self):
        return [r[1] for r in self.rows() if r[1] is not None]

    def group_titles(self):
        return [r[0] for r in self.rows() if r[1] is None]

    def badges(self):
        return [self.panel.badge_row.itemAt(i).widget().text() for i in range(self.panel.badge_row.count())]

    def file_item(self, rel):
        return next(i for i in self.panel._file_items if i.text(0) == rel)

    # ---- 结论条 ----
    def test_a_good_run_shows_a_green_conclusion_with_the_reason_code_as_a_badge(self):
        self.load()
        self.assertEqual(self.panel.banner.property("tone"), "good")
        self.assertEqual(self.panel.headline.text(), "正常完成")
        self.assertIn("ok", self.badges())
        self.assertIn("退出码 0", self.badges())
        self.assertEqual(self.panel.duration.text(), "用时 1 分 30 秒")

    def test_a_failed_run_is_red_and_says_why(self):
        self.load(reason="device_lost", detail="adb 掉线 120s", exit_code="1")
        self.assertEqual(self.panel.banner.property("tone"), "bad")
        self.assertEqual(self.panel.headline.text(), "设备离线")
        self.assertIn("adb 掉线 120s", self.panel.detail.text())

    def test_a_user_stop_is_amber_not_red(self):
        self.load(reason="user_stop", detail="cancelled", exit_code="143")
        self.assertEqual(self.panel.banner.property("tone"), "warn")

    def test_the_banner_restyles_when_the_next_run_has_a_different_outcome(self):
        self.load()
        self.assertEqual(self.panel.headline.property("tone"), "good")
        self.panel.load_run(str(make_run(self.tmp / "run_b", reason="crash", detail="boom", exit_code="1")))
        self.assertEqual((self.panel.banner.property("tone"), self.panel.headline.property("tone")), ("bad", "bad"))
        self.assertEqual(self.panel.badge_row.count(), 2, "旧徽章要清掉，不能越积越多")

    def test_an_old_run_without_an_outcome_file_does_not_crash_and_does_not_guess(self):
        self.load(outcome=False, lock={"domain": "cvd", "exp_id": "old", "claim": "running"})
        self.assertEqual(self.panel.headline.text(), "未记录")
        self.assertIn("没有写结局", self.panel.detail.text())
        self.assertEqual(self.panel.banner.property("tone"), "muted")

    # ---- 每件事只出现一次 ----
    def test_the_outcome_appears_only_in_the_banner_not_again_in_the_tree(self):
        self.load(lock={"platform": "linux", "exp_id": "e1", "claim": "running", "session_id": "", "agent_tool": ""})
        # 只看“信息分组”（摘要 / 配置摘要 / 重启台账）里的行；文件分组里本来就列着 state/outcome.json 这个文件名，那不是重复展示
        info = [r[1] for r in self.rows() if r[1] and not r[0].split("（")[0] in ("结果", "采样数据", "配置与输入", "结局证据", "日志", "脚本", "其它")]
        text = " ".join(str(x) for x in info).lower()
        self.assertTrue(info, "信息分组不该是空的，否则这条断言什么也没检查")
        for dup in ("outcome", "stop_reason", "triggered_by", "exit_code", "claim", "reason_code"):
            self.assertNotIn(dup, text, f"“{dup}” 不该再单列：结局只在顶部结论条里出现一次")
        self.assertNotIn("运行锁", " ".join(self.group_titles()))

    def test_the_starter_row_only_exists_when_someone_actually_started_it(self):
        self.load(lock={"platform": "linux", "exp_id": "e1", "claim": "running", "session_id": "", "agent_tool": ""})
        self.assertNotIn("发起", self.all_labels(), "人在命令行里直接发起的，会话和工具都是空，这一行不该出现")
        self.panel.load_run(str(make_run(self.tmp / "run_c", lock={"platform": "linux", "exp_id": "e2", "claim": "running",
                                                                    "session_id": "ses_abc", "agent_tool": "opencode"})))
        rows = {r[1]: r[2] for r in self.rows() if r[1]}
        self.assertEqual(rows["发起"], "opencode · ses_abc")
        self.panel.load_run(str(make_run(self.tmp / "run_e", lock={"platform": "linux", "exp_id": "e3", "claim": "running",
                                                                    "session_id": "ses_only", "agent_tool": ""})))
        rows = {r[1]: r[2] for r in self.rows() if r[1]}
        self.assertEqual(rows.get("发起会话"), "ses_only", "只有会话号时要说明它是会话号")
        self.assertNotIn("发起", rows)

    # ---- 标签不被截断 ----
    def test_labels_are_not_elided_and_files_show_their_full_relative_path(self):
        self.load()
        from PySide6.QtWidgets import QHeaderView
        tree = self.panel.info_tree
        self.assertEqual(tree.header().sectionResizeMode(0), QHeaderView.ResizeToContents)
        self.assertEqual(tree.textElideMode(), Qt.ElideNone)
        self.assertIn("round_1/trace_capture.txt", self.all_labels(), "完整相对路径，不是 “round_…”")
        self.assertIn("vmstat_derived.csv", self.all_labels())

    # ---- 文件分组 ----
    def test_files_are_grouped_by_declared_role_with_results_first(self):
        self.load()
        titles = self.group_titles()
        file_groups = [t for t in titles if t.split("（")[0] in ("结果", "采样数据", "配置与输入", "结局证据", "日志", "脚本", "其它")]
        self.assertEqual(file_groups[0], "结果（1）", "给人看的结果文件排最前")
        self.assertLess(titles.index(file_groups[0]), titles.index("摘要"), "文件区在摘要和配置之前")

    def test_without_artifacts_json_files_are_other_and_not_guessed(self):
        self.load(with_artifacts=False)
        titles = self.group_titles()
        self.assertTrue(any(t.startswith("其它（") for t in titles))
        self.assertFalse(any(t.startswith("结果（") for t in titles), "没有声明就不能自己宣布某个文件是“结果”")

    def test_the_file_area_is_never_hidden_but_minor_groups_start_collapsed(self):
        self.load()
        tree = self.panel.info_tree
        state = {tree.topLevelItem(i).text(0).split("（")[0]: tree.topLevelItem(i).isExpanded() for i in range(tree.topLevelItemCount())}
        self.assertTrue(state["结果"] and state["采样数据"] and state["配置与输入"])
        self.assertFalse(state["日志"], "日志是次要的，默认折叠")

    def test_a_directory_without_artifacts_json_has_its_only_file_group_expanded(self):
        """老运行目录全落在“其它”里；折叠起来的话，打开审计看到的就是一片空白。"""
        self.load(with_artifacts=False)
        tree = self.panel.info_tree
        other = next(tree.topLevelItem(i) for i in range(tree.topLevelItemCount()) if tree.topLevelItem(i).text(0).startswith("其它"))
        self.assertTrue(other.isExpanded())

    def test_results_are_bold(self):
        self.load()
        tree = self.panel.info_tree
        for i in range(tree.topLevelItemCount()):
            g = tree.topLevelItem(i)
            if g.text(0).startswith("结果"):
                self.assertTrue(g.child(0).font(0).bold())
                return
        self.fail("没找到“结果”分组")

    # ---- 大文件 ----
    def test_a_big_file_is_not_read_and_the_note_gives_the_path(self):
        run = self.load()
        big = run / "round_1" / "trace_capture.txt"
        with big.open("wb") as f:
            f.truncate(5 * 1024 * 1024)                       # 稀疏文件：不占磁盘，大小 5 MB
        self.panel.load_run(str(run))
        item = self.file_item("round_1/trace_capture.txt")
        self.assertIn("太大，不加载", item.text(1))
        real_open = Path.open
        opened = []

        def spy(self_, *a, **k):
            opened.append(str(self_))
            return real_open(self_, *a, **k)
        with mock.patch.object(Path, "open", spy):
            self.panel.info_tree.setCurrentItem(item)
        self.assertNotIn(str(big), opened, "超过阈值的文件根本不该被打开读取")
        self.assertEqual(self.panel.stack.currentIndex(), 2)
        self.assertIn(str(big), self.panel.note.text(), "要把路径留给用户")

    def test_a_small_text_file_is_previewed_as_monospace_text(self):
        self.load()
        self.panel.info_tree.setCurrentItem(self.file_item("runner.log"))
        self.assertEqual(self.panel.stack.currentIndex(), 0)
        self.assertIn("line1", self.panel.preview.toPlainText())

    def test_a_csv_is_shown_as_a_table_with_its_header(self):
        self.load()
        self.panel.info_tree.setCurrentItem(self.file_item("vmstat_derived.csv"))
        t = self.panel.table
        self.assertEqual(self.panel.stack.currentIndex(), 1)
        self.assertEqual([t.horizontalHeaderItem(i).text() for i in range(t.columnCount())], ["key", "start", "end", "delta"])
        self.assertEqual((t.rowCount(), t.item(1, 0).text(), t.item(1, 3).text()), (2, "pgscan_direct", "45"))
        self.assertTrue(t.item(1, 3).textAlignment() & Qt.AlignRight, "数字右对齐")
        self.assertIn("2 行", self.panel.preview_label.text())

    def test_a_long_csv_says_it_is_only_showing_the_first_rows(self):
        run = self.load()
        write(run, "long.csv", "a,b\n" + "\n".join(f"{i},{i}" for i in range(1000)))
        self.panel.load_run(str(run))
        self.panel.info_tree.setCurrentItem(self.file_item("long.csv"))
        self.assertEqual(self.panel.table.rowCount(), 300)
        self.assertIn("只显示前 300 行，共 1000 行", self.panel.preview_label.text(), "不能让人以为文件只有 300 行")

    def test_a_csv_that_is_not_really_tabular_falls_back_to_text(self):
        run = self.load()
        write(run, "weird.csv", "just one column\nanother line\n")
        self.panel.load_run(str(run))
        self.panel.info_tree.setCurrentItem(self.file_item("weird.csv"))
        self.assertEqual(self.panel.stack.currentIndex(), 0)

    def test_a_binary_file_does_not_crash_the_preview(self):
        self.load()
        self.panel.info_tree.setCurrentItem(self.file_item("round_1/trace_capture.txt"))
        self.assertEqual(self.panel.stack.currentIndex(), 0)

    # ---- 边界 ----
    def test_empty_missing_and_nonexistent_directories(self):
        self.panel.load_run("")
        self.assertEqual(self.panel.headline.text(), "还没有载入实验")
        self.panel.load_run(str(self.tmp / "nope"))
        self.assertEqual((self.panel.banner.property("tone"), self.panel.headline.text()), ("bad", "目录不存在"))
        (self.tmp / "empty").mkdir()
        self.panel.load_run(str(self.tmp / "empty"))
        self.assertEqual(self.panel.headline.text(), "未记录")

    def test_loading_another_run_replaces_everything_from_the_previous_one(self):
        self.load()
        n = self.panel.info_tree.topLevelItemCount()
        self.panel.load_run(str(make_run(self.tmp / "run_d")))
        self.assertEqual(self.panel.info_tree.topLevelItemCount(), n)
        written = [p for p in (self.tmp / "run_d").rglob("*") if p.is_file()]
        self.assertEqual(len(self.panel._file_items), len(written), "每个文件恰好一项，不多不少")

    # ---- 对外接口（main_window 依赖的）----
    def test_config_summary_rows_still_navigate_to_the_config_page(self):
        self.load()
        got = []
        self.panel.config_key_activated.connect(got.append)
        tree = self.panel.info_tree
        for i in range(tree.topLevelItemCount()):
            g = tree.topLevelItem(i)
            if g.text(0) == "配置摘要":
                self.assertFalse(g.isExpanded(), "配置摘要默认折叠：结论和结果文件才是重点")
                self.panel._on_item_clicked(g.child(0), 0)
        self.assertEqual(got, ["config.backend.name"])

    def test_ctrl_click_on_a_file_asks_the_editor_to_open_it(self):
        run = self.load()
        got = []
        self.panel.open_editor_requested.connect(got.append)
        with mock.patch.object(QApplication, "keyboardModifiers", return_value=Qt.ControlModifier):
            self.panel._on_item_clicked(self.file_item("runner.log"), 0)
        self.assertEqual(got, [str(run / "runner.log")])

    def test_the_editor_button_opens_the_selected_file(self):
        run = self.load()
        got = []
        self.panel.open_editor_requested.connect(got.append)
        self.panel.info_tree.setCurrentItem(self.file_item("runner.log"))
        self.panel.btn_editor.click()
        self.assertEqual(got[-1], str(run / "runner.log"))

    def test_the_public_attributes_main_window_relies_on_exist(self):
        for attr in ("btn_load", "dir_combo", "btn_open_dir", "btn_editor", "update_candidates", "load_run",
                     "open_editor_requested", "config_key_activated", "open_path_requested"):
            getattr(self.panel, attr)                       # 缺了会 AttributeError，错误信息里就有名字


if __name__ == "__main__":
    unittest.main()
