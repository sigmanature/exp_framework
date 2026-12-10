"""路径引擎（experiment/confpath.py）与 expf edit / expf diff（edit.py）。"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework import edit as edit_mod  # noqa: E402
from exp_framework.experiment import confpath as cp  # noqa: E402

BASE = {
    "config_version": 2,
    "config": {
        "exp_ctx": {"exp_name": "t", "platform": "pixel"},
        "backend": {"name": "prepare_only", "config": {"group": "16k"}},
        "sysctl_nodes": [
            {"param": "kfragd_enabled", "path": "/proc/sys/vm/kfragd_enabled", "expected": "0"},
            {"param": "mthp_16k", "path": "/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled", "expected": "[always]"},
        ],
        "zram": {"device": "zram0", "disksize": 8589934592, "multi_pages_bypass": 0},
    },
    "sample_config": {"enabled": False, "vmstat": {"interval_s": 5}},
}


class ParseTest(unittest.TestCase):
    def test_steps(self):
        self.assertEqual(cp.parse("config.zram.disksize"), ["config", "zram", "disksize"])
        self.assertEqual(cp.parse("config.sysctl_nodes[param=mthp_16k].expected"),
                         ["config", "sysctl_nodes", ("sel", "param=mthp_16k"), "expected"])
        self.assertEqual(cp.parse("a[0].b"), ["a", ("idx", "0"), "b"])
        self.assertEqual(cp.parse("a[x=1][y=2]"), ["a", ("sel", "x=1"), ("sel", "y=2")])

    def test_a_dot_inside_a_selector_value_does_not_split_the_path(self):
        self.assertEqual(cp.parse("nodes[param=a.b].expected"), ["nodes", ("sel", "param=a.b"), "expected"])

    def test_bad_paths(self):
        for bad in ("", "  ", "a..b", "a.[x=1]", ".a", "a[]", "a[b", "a[nonsense]"):
            with self.subTest(path=bad), self.assertRaises(cp.PathError):
                cp.parse(bad)

    def test_values_are_json_or_string(self):
        for text, want in (("1", 1), ("true", True), ('"1"', "1"), ("null", None), ("[always]", "[always]"),
                           ('["a","b"]', ["a", "b"]), ("lz4", "lz4"), ("0-3", "0-3"), ("1.5", 1.5), ("", "")):
            with self.subTest(text=text):
                self.assertEqual(cp.parse_value(text), want)


class GetSetTest(unittest.TestCase):
    def test_get(self):
        self.assertEqual(cp.get(BASE, "config.zram.disksize"), 8589934592)
        self.assertEqual(cp.get(BASE, "config.sysctl_nodes[param=mthp_16k].expected"), "[always]")
        self.assertEqual(cp.get(BASE, "config.sysctl_nodes[0].param"), "kfragd_enabled")

    def test_get_errors_name_the_segment_and_suggest(self):
        with self.assertRaises(cp.PathError) as c:
            cp.get(BASE, "config.zraam.disksize")
        self.assertIn("是不是 'zram'", str(c.exception))
        with self.assertRaises(cp.PathError) as c:
            cp.get(BASE, "config.sysctl_nodes[param=nope].expected")
        self.assertIn("kfragd_enabled", str(c.exception), "找不到时列出现有的")
        with self.assertRaises(cp.PathError):
            cp.get(BASE, "config.zram.disksize.x")

    def test_set_does_not_touch_the_input(self):
        before = copy.deepcopy(BASE)
        new = cp.set_value(BASE, "config.zram.multi_pages_bypass", 1)
        self.assertEqual(BASE, before)
        self.assertEqual(new["config"]["zram"]["multi_pages_bypass"], 1)

    def test_set_by_selector_changes_exactly_that_element(self):
        new = cp.set_value(BASE, "config.sysctl_nodes[param=mthp_16k].expected", "[never]")
        self.assertEqual([n["expected"] for n in new["config"]["sysctl_nodes"]], ["0", "[never]"])

    def test_set_creates_missing_intermediate_objects(self):
        new = cp.set_value(BASE, "config.precondition.mode", "once")
        self.assertEqual(new["config"]["precondition"], {"mode": "once"})
        new = cp.set_value(BASE, "sample_config.thermal.interval_s", 10)
        self.assertEqual(new["sample_config"]["thermal"], {"interval_s": 10})

    def test_set_with_a_selector_that_matches_nothing_is_an_error_not_an_insert(self):
        with self.assertRaises(cp.PathError) as c:
            cp.set_value(BASE, "config.sysctl_nodes[param=brand_new].expected", "1")
        self.assertIn("append", str(c.exception))

    def test_replacing_a_whole_element_by_selector_also_refuses_to_insert_when_nothing_matches(self):
        """选择器在路径最后一步（整个元素替换）时，匹配不到同样是错误，不是悄悄追加。"""
        node = {"param": "z", "path": "/p", "expected": "1"}
        with self.assertRaises(cp.PathError) as c:
            cp.set_value(BASE, "config.sysctl_nodes[param=nope]", node)
        self.assertIn("append", str(c.exception))
        # 匹配得到就是整个元素替换
        new = cp.set_value(BASE, "config.sysctl_nodes[param=mthp_16k]", node)
        self.assertEqual([n["param"] for n in new["config"]["sysctl_nodes"]], ["kfragd_enabled", "z"])

    def test_ambiguous_selector(self):
        dup = copy.deepcopy(BASE)
        dup["config"]["sysctl_nodes"].append(dict(dup["config"]["sysctl_nodes"][0]))
        with self.assertRaises(cp.PathError) as c:
            cp.set_value(dup, "config.sysctl_nodes[param=kfragd_enabled].expected", "1")
        self.assertIn("不唯一", str(c.exception))

    def test_index_out_of_range(self):
        with self.assertRaises(cp.PathError) as c:
            cp.set_value(BASE, "config.sysctl_nodes[9].expected", "1")
        self.assertIn("越界", str(c.exception))

    def test_type_confusion_is_reported(self):
        with self.assertRaises(cp.PathError):
            cp.set_value(BASE, "config.zram.disksize.sub", 1)          # 整数不是对象
        with self.assertRaises(cp.PathError):
            cp.set_value(BASE, "config.zram[param=x].a", 1)            # 对象不是数组


class UnsetAppendTest(unittest.TestCase):
    def test_unset_a_key_and_an_element(self):
        self.assertNotIn("multi_pages_bypass", cp.unset(BASE, "config.zram.multi_pages_bypass")["config"]["zram"])
        new = cp.unset(BASE, "config.sysctl_nodes[param=kfragd_enabled]")
        self.assertEqual([n["param"] for n in new["config"]["sysctl_nodes"]], ["mthp_16k"])

    def test_unset_something_absent_is_an_error_not_silence(self):
        with self.assertRaises(cp.PathError):
            cp.unset(BASE, "config.zram.nope")
        with self.assertRaises(cp.PathError):
            cp.unset(BASE, "config.sysctl_nodes[param=nope]")

    def test_append_to_an_existing_array_and_to_a_missing_one(self):
        node = {"param": "x", "path": "/p", "expected": "1"}
        new = cp.append(BASE, "config.sysctl_nodes", node)
        self.assertEqual(len(new["config"]["sysctl_nodes"]), 3)
        self.assertEqual(new["config"]["sysctl_nodes"][-1], node)
        new = cp.append(BASE, "config.boot_params", {"param": "a", "expected": "b"})
        self.assertEqual(new["config"]["boot_params"], [{"param": "a", "expected": "b"}])

    def test_append_refuses_a_non_array_and_an_element_path(self):
        with self.assertRaises(cp.PathError) as c:
            cp.append(BASE, "config.zram.disksize", 1)
        self.assertIn("不是数组", str(c.exception))
        with self.assertRaises(cp.PathError):
            cp.append(BASE, "config.sysctl_nodes[param=mthp_16k]", 1)


class DiffTest(unittest.TestCase):
    def test_same_is_empty(self):
        self.assertEqual(cp.diff(BASE, copy.deepcopy(BASE)), [])

    def test_changed_added_removed(self):
        new = cp.unset(cp.set_value(cp.set_value(BASE, "config.zram.multi_pages_bypass", 1), "config.zram.new", "x"),
                       "config.backend.config.group")
        rows = {r["path"]: r for r in cp.diff(BASE, new)}
        self.assertEqual(rows["config.zram.multi_pages_bypass"]["kind"], "changed")
        self.assertEqual(rows["config.zram.new"]["kind"], "added")
        self.assertEqual(rows["config.backend.config.group"]["kind"], "removed")

    def test_list_elements_are_named_by_param_not_by_position(self):
        new = cp.set_value(BASE, "config.sysctl_nodes[param=mthp_16k].expected", "[never]")
        self.assertEqual([r["path"] for r in cp.diff(BASE, new)], ["config.sysctl_nodes[param=mthp_16k].expected"])

    def test_inserting_in_front_does_not_make_everything_after_it_look_changed(self):
        a = copy.deepcopy(BASE)
        b = copy.deepcopy(BASE)
        b["config"]["sysctl_nodes"].insert(0, {"param": "first", "path": "/p", "expected": "1"})
        rows = cp.diff(a, b)
        self.assertEqual({r["kind"] for r in rows}, {"added"})
        self.assertTrue(all("param=first" in r["path"] for r in rows))

    def test_an_empty_container_that_gains_content_is_not_reported_as_deleted(self):
        """`vmstat: {}` 追加 extra_keys 之后，vmstat 还在，只多了下面的键。不能报成“删了 vmstat、又加了 vmstat.extra_keys”。"""
        a = {"sample_config": {"vmstat": {}}}
        b = {"sample_config": {"vmstat": {"extra_keys": ["x"]}}}
        self.assertEqual([(r["path"], r["kind"]) for r in cp.diff(a, b)], [("sample_config.vmstat.extra_keys", "added")])
        self.assertEqual([(r["path"], r["kind"]) for r in cp.diff(b, a)], [("sample_config.vmstat.extra_keys", "removed")])

    def test_a_genuinely_removed_empty_container_is_still_reported(self):
        self.assertEqual([(r["path"], r["kind"]) for r in cp.diff({"s": {"vmstat": {}}}, {"s": {}})], [("s.vmstat", "removed")])
        self.assertEqual([(r["path"], r["kind"]) for r in cp.diff({"s": {}}, {"s": {"vmstat": {}}})], [("s.vmstat", "added")])

    def test_scalar_arrays_report_item_changes_instead_of_dumping_everything(self):
        a = {"v": {"keys": [f"k{i}" for i in range(300)]}}
        b = {"v": {"keys": [f"k{i}" for i in range(300)] + ["extra"]}}
        (row,) = cp.diff(a, b)
        self.assertEqual((row["added_items"], row["removed_items"]), (["extra"], []))
        line = cp.render_diff([row])[0]
        self.assertIn("300 → 301 项", line)
        self.assertLess(len(line), 120)


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_edit_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "base.json"
        self.base.write_text(edit_mod.dump(BASE), encoding="utf-8")

    def run_edit(self, *args, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = edit_mod.run_edit(str(self.base), list(args), **kw)
        return rc, out.getvalue(), err.getvalue()

    def test_default_is_a_preview_that_writes_nothing(self):
        before = self.base.read_text()
        rc, out, _ = self.run_edit(("set", "zram.multi_pages_bypass=1"))
        self.assertEqual(rc, 0)
        self.assertIn("~ config.zram.multi_pages_bypass: 0 → 1", out)
        self.assertIn("未写出（预览）", out)
        self.assertEqual(self.base.read_text(), before)
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["base.json"])

    def test_output_file_has_exactly_the_requested_change_and_the_repo_format(self):
        o = self.tmp / "new.json"
        rc, out, _ = self.run_edit(("set", "zram.comp_algorithm=lz4"), ("set", "sysctl_nodes[param=mthp_16k].expected=[never]"),
                                   output=str(o))
        self.assertEqual(rc, 0)
        new = json.loads(o.read_text())
        self.assertEqual(new["config"]["zram"]["comp_algorithm"], "lz4")
        self.assertEqual(new["config"]["sysctl_nodes"][1]["expected"], "[never]")
        self.assertEqual({r["path"] for r in cp.diff(BASE, new)},
                         {"config.zram.comp_algorithm", "config.sysctl_nodes[param=mthp_16k].expected"})
        text = o.read_text()
        self.assertTrue(text.endswith("}\n"))
        self.assertIn('  "config_version": 2', text, "2 空格缩进")
        self.assertEqual(text, edit_mod.dump(new), "写出的就是 dump(新配置)：格式固定，git diff 只有真正改动的行")

    def test_chinese_is_not_escaped(self):
        o = self.tmp / "zh.json"
        self.run_edit(("set", "sysctl_nodes[param=mthp_16k].description=打开 16K 大页"), output=str(o))
        self.assertIn("打开 16K 大页", o.read_text(encoding="utf-8"))

    def test_in_place_overwrites_the_input_atomically(self):
        rc, _, _ = self.run_edit(("set", "zram.multi_pages_bypass=1"), in_place=True)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(self.base.read_text())["config"]["zram"]["multi_pages_bypass"], 1)
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["base.json"], "没有遗留临时文件")

    def test_existing_output_is_refused_unless_forced(self):
        o = self.tmp / "exists.json"
        o.write_text("KEEP")
        rc, _, err = self.run_edit(("set", "zram.multi_pages_bypass=1"), output=str(o))
        self.assertEqual(rc, 2)
        self.assertIn("已存在", err)
        self.assertEqual(o.read_text(), "KEEP")
        rc, _, _ = self.run_edit(("set", "zram.multi_pages_bypass=1"), output=str(o), force=True)
        self.assertEqual(rc, 0)
        self.assertNotEqual(o.read_text(), "KEEP")

    def test_an_invalid_result_is_never_written(self):
        o = self.tmp / "bad.json"
        rc, _, err = self.run_edit(("set", "sysctl_nodes[param=mthp_16k].expcted=1"), output=str(o))
        self.assertEqual(rc, 2)
        self.assertIn("改完之后的配置不合法，未写出", err)
        self.assertIn("是不是 'expected'", err)
        self.assertFalse(o.exists())

    def test_in_place_with_an_invalid_result_leaves_the_original_untouched(self):
        before = self.base.read_text()
        rc, _, _ = self.run_edit(("set", "rounds=0"), in_place=True)
        self.assertEqual(rc, 2)
        self.assertEqual(self.base.read_text(), before)

    def test_a_bad_path_names_which_operation_failed(self):
        rc, _, err = self.run_edit(("set", "zram.disksize=1"), ("set", "zraam.disksize=1"))
        self.assertEqual(rc, 2)
        self.assertIn("第 2 个操作 --set zraam.disksize=1", err)
        self.assertIn("是不是 'zram'", err)

    def test_operations_run_in_the_order_given(self):
        rc, out, _ = self.run_edit(("append", "sysctl_nodes={\"param\":\"x\",\"path\":\"/p\",\"expected\":\"1\"}"),
                                   ("set", "sysctl_nodes[param=x].expected=\"2\""), ("unset", "sysctl_nodes[param=kfragd_enabled]"))
        self.assertEqual(rc, 0, out)
        self.assertIn("param=x", out)

    def test_short_paths_are_completed(self):
        rc, out, _ = self.run_edit(("set", "zram.multi_pages_bypass=1"), ("set", "vmstat.interval_s=10"), ("set", "rounds=3"))
        self.assertEqual(rc, 0, out)
        self.assertIn("config.zram.multi_pages_bypass", out)
        self.assertIn("sample_config.vmstat.interval_s", out)
        self.assertIn("config.rounds", out)

    def test_a_number_for_a_string_field_is_converted_by_the_declaration_and_said_out_loud(self):
        """`expected=2` 命令行里会被解析成整数；声明是字符串时按声明转成 "2"，并提示，而不是让用户去记引号。"""
        o = self.tmp / "c.json"
        rc, out, _ = self.run_edit(("set", "sysctl_nodes[param=kfragd_enabled].expected=1"), output=str(o))
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(o.read_text())["config"]["sysctl_nodes"][0]["expected"], "1")
        self.assertIn("声明是字符串，已把 1 当作 \"1\"", out)

    def test_conversion_does_not_hide_a_real_type_error(self):
        """转换只做数字 / 布尔 -> 字符串；声明是布尔的字段写了字符串，仍由校验拒绝。"""
        rc, _, err = self.run_edit(("set", "precondition.restart=\"yes\""))
        self.assertEqual(rc, 2)
        self.assertIn("应为 boolean", err)

    def test_numbers_stay_numbers_where_the_field_is_an_integer(self):
        o = self.tmp / "n.json"
        rc, out, _ = self.run_edit(("set", "zram.swap_priority=50"), output=str(o))
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(o.read_text())["config"]["zram"]["swap_priority"], 50)
        self.assertNotIn("声明是字符串", out)

    def test_a_misspelled_head_is_caught_before_it_can_grow_a_stray_top_level_key(self):
        rc, _, err = self.run_edit(("set", "zraam.disksize=1"))
        self.assertEqual(rc, 2)
        self.assertIn("路径开头 'zraam' 不是已知的配置键（是不是 'zram'？）", err)

    def test_a_set_with_no_equals_sign(self):
        rc, _, err = self.run_edit(("set", "zram.multi_pages_bypass"))
        self.assertEqual(rc, 2)
        self.assertIn("需要 路径=值", err)

    def test_no_operations(self):
        rc, _, err = self.run_edit()
        self.assertEqual(rc, 2)
        self.assertIn("没有任何操作", err)

    def test_unreadable_input(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = edit_mod.run_edit(str(self.tmp / "nope.json"), [("set", "rounds=2")])
        self.assertEqual(rc, 2)
        self.assertIn("找不到配置", err.getvalue())

    def test_json_output(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = edit_mod.run_edit(str(self.base), [("set", "zram.multi_pages_bypass=1")], as_json=True)
        d = json.loads(out.getvalue())
        self.assertEqual((rc, d["ok"], d["written"], d["validated"]), (0, True, False, True))
        self.assertEqual(d["changes"][0]["path"], "config.zram.multi_pages_bypass")

    def test_json_failure_is_also_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = edit_mod.run_edit(str(self.base), [("set", "zraam.x=1")], as_json=True)
        d = json.loads(out.getvalue())
        self.assertEqual((rc, d["ok"]), (2, False))
        self.assertIn("路径开头 'zraam'", d["error"])

    def test_warns_when_an_array_shadows_the_default_layer(self):
        rc, out, _ = self.run_edit(("append", "vmstat.keys=thp_fault_alloc"))
        self.assertEqual(rc, 0)
        self.assertIn("整表替换默认值", out)
        from exp_framework.experiment.config import load_default_sample_config
        self.assertIn(f"默认值有 {len(load_default_sample_config()['vmstat']['keys'])} 项", out)

    def test_no_shadow_warning_when_the_array_was_already_written(self):
        base = copy.deepcopy(BASE)
        base["sample_config"]["vmstat"]["keys"] = ["a", "b"]
        self.base.write_text(edit_mod.dump(base), encoding="utf-8")
        rc, out, _ = self.run_edit(("append", "vmstat.keys=c"))
        self.assertEqual(rc, 0)
        self.assertNotIn("整表替换", out)

    def test_no_shadow_warning_for_ordinary_edits(self):
        rc, out, _ = self.run_edit(("set", "zram.multi_pages_bypass=1"))
        self.assertNotIn("⚠", out)


class ShorthandTest(unittest.TestCase):
    """少敲字：`backend.X` 省掉 `.config`；裸 `路径=值` 不用写 --set / --append（有值就改、没有就新增、数组上单个元素就追加）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_short_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "base.json"
        self.base.write_text(edit_mod.dump(BASE), encoding="utf-8")

    def edit(self, *bare, ops=()):
        """和命令行一样：裸的 路径=值 在前、显式操作在后。返回 (退出码, 标准输出, 错误输出, 写出后的配置或 None)"""
        out, err = io.StringIO(), io.StringIO()
        o = self.tmp / "out.json"
        o.unlink(missing_ok=True)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = edit_mod.run_edit(str(self.base), [("auto", t) for t in bare] + list(ops), output=str(o))
        return rc, out.getvalue(), err.getvalue(), (json.loads(o.read_text()) if o.exists() else None)

    def ok(self, *bare, ops=()):
        """必须成功：失败时把命令的输出带进断言信息，而不是让后面对 None 取下标崩成看不懂的 TypeError。"""
        rc, out, err, new = self.edit(*bare, ops=ops)
        self.assertEqual(rc, 0, out + err)
        return out, new

    # ---- backend 省略 .config ----
    def test_backend_parameter_without_dot_config(self):
        self.assertEqual(edit_mod.normalize_path(BASE, "backend.group"), "config.backend.config.group")
        rc, out, _, new = self.edit("backend.group=4k")
        self.assertEqual(rc, 0, out)
        self.assertEqual(new["config"]["backend"]["config"]["group"], "4k")
        self.assertIn("~ config.backend.config.group", out, "输出里仍是完整路径：写进文件的就是这个结构，输出要和它一致")

    def test_the_full_form_and_name_still_mean_what_they_always_meant(self):
        for given, want in (("backend.config.group", "config.backend.config.group"), ("config.backend.config.group", "config.backend.config.group"),
                            ("backend.name", "config.backend.name"), ("backend", "config.backend"), ("backend.config", "config.backend.config")):
            with self.subTest(given=given):
                self.assertEqual(edit_mod.normalize_path(BASE, given), want)

    def test_other_blocks_are_not_touched_by_the_backend_shortcut(self):
        for given, want in (("zram.disksize", "config.zram.disksize"), ("platform.cooldown", "config.platform.cooldown"),
                            ("vmstat.keys", "sample_config.vmstat.keys"), ("config.exp_ctx.exp_name", "config.exp_ctx.exp_name")):
            with self.subTest(given=given):
                self.assertEqual(edit_mod.normalize_path(BASE, given), want)

    def test_unset_and_explicit_set_accept_the_shortcut_too(self):
        rc, out, _, new = self.edit(ops=[("unset", "backend.group")])
        self.assertEqual(rc, 0, out)
        self.assertNotIn("group", new["config"]["backend"]["config"])
        rc, out, _, new = self.edit(ops=[("set", "backend.group=2k")])
        self.assertEqual(new["config"]["backend"]["config"]["group"], "2k")

    def test_a_misspelt_backend_parameter_is_still_rejected_by_validation(self):
        """简写不等于放过拼错：补成 backend.config.<拼错的名字> 之后，由后端自己的参数校验拒绝。
        用声明了 params 的后端（readahead）来测。没声明 params 的后端（如 prepare_only / idle / memstress）本来就不检查参数名，
        完整路径 `backend.config.gruop` 同样放过——那是后端缺声明，不是简写的问题。"""
        cfg = copy.deepcopy(BASE)
        cfg["config"]["backend"] = {"name": "readahead", "config": {"file": "/data/f"}}
        self.base.write_text(edit_mod.dump(cfg), encoding="utf-8")
        for given in ("backend.fiel=/data/g", "backend.config.fiel=/data/g"):
            with self.subTest(given=given):
                rc, _, err, new = self.edit(given)
                self.assertEqual(rc, 2)
                self.assertIsNone(new)
                self.assertIn("fiel", err)
        _, new = self.ok("backend.file=/data/g")
        self.assertEqual(new["config"]["backend"]["config"]["file"], "/data/g")

    # ---- 裸 路径=值 ----
    def test_existing_scalar_is_changed(self):
        out, new = self.ok("zram.disksize=1073741824")
        self.assertEqual(new["config"]["zram"]["disksize"], 1073741824)
        self.assertIn("~ config.zram.disksize: 8589934592 → 1073741824", out)

    def test_missing_key_in_an_object_is_added(self):
        out, new = self.ok("rounds=3")
        self.assertEqual(new["config"]["rounds"], 3)
        self.assertIn("+ config.rounds = 3", out)

    def test_element_selected_by_name_is_changed(self):
        _, new = self.ok("sysctl_nodes[param=kfragd_enabled].expected=1")
        self.assertEqual(new["config"]["sysctl_nodes"][0]["expected"], "1")

    def test_a_single_object_on_an_existing_array_is_appended(self):
        rc, out, _, new = self.edit('sysctl_nodes={"param":"x","path":"/proc/x","expected":"1"}')
        self.assertEqual(rc, 0, out)
        nodes = new["config"]["sysctl_nodes"]
        self.assertEqual([n["param"] for n in nodes], ["kfragd_enabled", "mthp_16k", "x"], "追加在末尾，原来两项都在")
        self.assertIn("已追加一项", out, "要告诉用户它被解释成了追加")

    def test_a_json_array_on_an_existing_array_replaces_it(self):
        rc, out, _, new = self.edit('sysctl_nodes=[{"param":"only","path":"/proc/o","expected":"1"}]')
        self.assertEqual(rc, 0, out)
        self.assertEqual([n["param"] for n in new["config"]["sysctl_nodes"]], ["only"])
        self.assertNotIn("已追加", out)

    def test_a_single_value_on_a_declared_array_that_does_not_exist_yet_creates_it(self):
        rc, out, _, new = self.edit("vmstat.extra_keys=thp_fault_alloc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(new["sample_config"]["vmstat"]["extra_keys"], ["thp_fault_alloc"])
        self.assertIn("已追加一项", out)

    def test_a_second_single_value_extends_the_same_array(self):
        _, new = self.ok("vmstat.extra_keys=a", "vmstat.extra_keys=b")
        self.assertEqual(new["sample_config"]["vmstat"]["extra_keys"], ["a", "b"])

    def test_unquoted_bracket_list_is_refused_instead_of_becoming_a_weird_string(self):
        rc, _, err, new = self.edit("vmstat.extra_keys=[a,b]")
        self.assertEqual(rc, 2)
        self.assertIsNone(new)
        self.assertIn("像是数组", err)
        self.assertIn("加引号", err)

    def test_bracketed_literal_values_like_never_are_still_plain_strings(self):
        """sysctl 的取值本来就长这样（THP 开关读出来是 [never]），不能因为带方括号就被当成数组。"""
        _, new = self.ok("sysctl_nodes[param=mthp_16k].expected=[never]")
        self.assertEqual(new["config"]["sysctl_nodes"][1]["expected"], "[never]")

    def test_missing_named_element_is_an_error_that_says_how_to_add_one(self):
        rc, _, err, new = self.edit("sysctl_nodes[param=nope].expected=1")
        self.assertEqual(rc, 2)
        self.assertIsNone(new)
        self.assertIn("第 1 个操作 sysctl_nodes[param=nope].expected=1", err, "显示用户敲的原样，不出现内部操作名")
        self.assertNotIn("--auto", err)
        # 要断言“我们想让用户看到的写法”：既有的底层报错也含“整个对象”，但它叫人去用 --append，
        # 而这次改动的目的正是让人不必再写 --append，所以裸写时的提示必须是“直接写 路径=对象”。
        self.assertIn("值是对象就是追加一项", err)
        self.assertNotIn("--append", err)

    def test_explicit_set_keeps_its_old_meaning_of_replace(self):
        """--set 一个单值给数组 = 替换（然后被校验拒绝）；不会被偷偷改成追加。"""
        rc, _, err, new = self.edit(ops=[("set", "vmstat.extra_keys=thp_fault_alloc")])
        self.assertEqual(rc, 2)
        self.assertIsNone(new)

    def test_explicit_append_still_appends(self):
        _, new = self.ok(ops=[("append", "vmstat.extra_keys=thp_fault_alloc")])
        self.assertEqual(new["sample_config"]["vmstat"]["extra_keys"], ["thp_fault_alloc"])

    def test_bare_assignments_run_before_flagged_ones_in_the_order_given(self):
        _, new = self.ok("zram.disksize=1", "zram.disksize=2", ops=[("set", "zram.disksize=3")])
        self.assertEqual(new["config"]["zram"]["disksize"], 3)

    def test_shadow_warning_still_fires_for_a_bare_keys_assignment(self):
        """`vmstat.keys=["x"]` 整表替换默认键表：裸写也要提示（原来只在 --set / --append 下提示）。"""
        rc, out, _, _ = self.edit('vmstat.keys=["thp_fault_alloc"]')
        self.assertEqual(rc, 0, out)
        self.assertIn("extra_keys", out)

    def test_matrix_axis_accepts_the_shortcut_too(self):
        from exp_framework import matrix as mx
        cells = mx.expand([("b", BASE)], [mx.parse_axis("backend.group=4k,2k")])
        self.assertEqual([c["config"]["config"]["backend"]["config"]["group"] for c in cells], ["4k", "2k"])


class BareArgumentsThroughTheCliTest(unittest.TestCase):
    """真的走 argparse：位置参数收集、与 -o 的相对位置、与显式操作混用。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_bare_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "base.json"
        self.base.write_text(edit_mod.dump(BASE), encoding="utf-8")

    def cli(self, *argv):
        from exp_framework import cli
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(["edit", *argv])
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def test_bare_assignments_after_the_file_with_output_after(self):
        o = self.tmp / "o.json"
        rc, _, _ = self.cli(str(self.base), "backend.group=4k", "zram.disksize=1", "-o", str(o))
        self.assertEqual(rc, 0)
        new = json.loads(o.read_text())
        self.assertEqual((new["config"]["backend"]["config"]["group"], new["config"]["zram"]["disksize"]), ("4k", 1))

    def test_output_option_before_the_file_also_works(self):
        o = self.tmp / "o.json"
        rc, _, _ = self.cli("-o", str(o), str(self.base), "backend.group=4k")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(o.read_text())["config"]["backend"]["config"]["group"], "4k")

    def test_mixed_with_flagged_operations(self):
        o = self.tmp / "o.json"
        rc, _, _ = self.cli(str(self.base), "backend.group=4k", "--unset", "zram.multi_pages_bypass", "-o", str(o))
        self.assertEqual(rc, 0)
        new = json.loads(o.read_text())
        self.assertEqual(new["config"]["backend"]["config"]["group"], "4k")
        self.assertNotIn("multi_pages_bypass", new["config"]["zram"])

    def test_no_operation_at_all_is_still_an_error(self):
        rc, _, err = self.cli(str(self.base))
        self.assertEqual(rc, 2)
        self.assertIn("没有任何操作", err)

    def test_the_old_flags_work_exactly_as_before(self):
        o = self.tmp / "o.json"
        rc, _, _ = self.cli(str(self.base), "--set", "backend.config.group=2k", "-o", str(o))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(o.read_text())["config"]["backend"]["config"]["group"], "2k")


class ExtraKeysTest(unittest.TestCase):
    """vmstat / counters 的 extra_keys：在默认键表（或用户写的 keys）基础上追加，不必抄整张表。"""

    def keys(self, **sections):
        from exp_framework.experiment.config import resolve_sample_config
        return resolve_sample_config(sections)

    def test_extra_keys_are_appended_to_the_default_table_in_order_without_duplicates(self):
        default = self.keys(vmstat={})["vmstat"]["keys"]
        got = self.keys(vmstat={"extra_keys": ["thp_fault_alloc", default[0], "my_new", "thp_fault_alloc"]})["vmstat"]
        self.assertEqual(got["keys"], default + ["thp_fault_alloc", "my_new"] if "thp_fault_alloc" not in default
                         else default + ["my_new"])
        self.assertNotIn("extra_keys", got, "合并后已并入 keys，不再单独存在")

    def test_it_also_works_on_top_of_keys_the_user_wrote(self):
        self.assertEqual(self.keys(vmstat={"keys": ["a", "b"], "extra_keys": ["c", "a"]})["vmstat"]["keys"], ["a", "b", "c"])

    def test_without_extra_keys_nothing_changes(self):
        self.assertEqual(self.keys(vmstat={"keys": ["a"]})["vmstat"]["keys"], ["a"])

    def test_counters_has_it_too(self):
        got = self.keys(counters={"extra_keys": ["zzz"]})["counters"]["keys"]
        self.assertEqual(got[-1], "zzz")

    def test_it_is_declared_so_validate_accepts_it_and_typos_are_caught(self):
        from exp_framework.experiment.validation import sample_config_errors
        self.assertEqual(sample_config_errors({"vmstat": {"extra_keys": ["a"]}}), [])
        errs = sample_config_errors({"vmstat": {"extra_key": ["a"]}})
        self.assertTrue(any("是不是 'extra_keys'" in e for e in errs), errs)
        self.assertTrue(any("应为 array" in e for e in sample_config_errors({"vmstat": {"extra_keys": "a"}})))

    def test_samplers_whose_keys_pair_with_cols_do_not_get_it(self):
        """thermal / cpufreq 的 keys 和 cols 一一对应，只追加 keys 会错位，所以没有 extra_keys。"""
        from exp_framework.experiment.validation import sample_config_errors
        self.assertTrue(sample_config_errors({"thermal": {"extra_keys": ["a"]}}))

    def test_the_merged_keys_are_what_the_sampler_actually_reads(self):
        """采样器读的是合并后的结果：extra_keys 加进去的键确实出现在 probe 的 keys 里。"""
        from exp_framework.experiment.config import resolve_sample_config
        from exp_framework.experiment.validation import sampler_config_keys
        merged = resolve_sample_config({"vmstat": {"extra_keys": ["my_new"]}})["vmstat"]
        cls = next(c for c in sampler_config_keys()["vmstat"] if getattr(c, "manifest", None) is not None)
        probes = cls.manifest and __import__("exp_framework.experiment.manifest", fromlist=["x"]).to_probes(
            cls.manifest, "vmstat", {k: v for k, v in merged.items() if k != "enabled"})
        self.assertIn("my_new", probes[0]["keys"])

    def test_edit_points_at_extra_keys_when_keys_would_shadow_the_default(self):
        tmp = Path(tempfile.mkdtemp(prefix="expf_xk_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        base = tmp / "b.json"
        base.write_text(edit_mod.dump(BASE), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            edit_mod.run_edit(str(base), [("append", "vmstat.keys=thp_fault_alloc")])
        self.assertIn("请改用 sample_config.vmstat.extra_keys（追加）", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            edit_mod.run_edit(str(base), [("append", "vmstat.extra_keys=thp_fault_alloc")])
        self.assertNotIn("⚠", out.getvalue(), "用对了 extra_keys 就不该再警告")


class DiffCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_diff_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def files(self, a, b):
        pa, pb = self.tmp / "a.json", self.tmp / "b.json"
        pa.write_text(json.dumps(a))
        pb.write_text(json.dumps(b))
        return str(pa), str(pb)

    def run_diff(self, a, b, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = edit_mod.run_diff(*self.files(a, b), **kw)
        return rc, out.getvalue(), err.getvalue()

    def test_exit_codes_follow_diff(self):
        self.assertEqual(self.run_diff(BASE, BASE)[0], 0)
        rc, out, _ = self.run_diff(BASE, cp.set_value(BASE, "config.zram.multi_pages_bypass", 1))
        self.assertEqual(rc, 1)
        self.assertIn("共 1 处差异", out)

    def test_unreadable(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = edit_mod.run_diff(str(self.tmp / "no1.json"), str(self.tmp / "no2.json"))
        self.assertEqual(rc, 2)

    def test_json(self):
        rc, out, _ = self.run_diff(BASE, cp.set_value(BASE, "config.zram.multi_pages_bypass", 1), as_json=True)
        d = json.loads(out)
        self.assertEqual((rc, d["same"], len(d["changes"])), (1, False, 1))


class CliTest(unittest.TestCase):
    def test_operations_keep_their_command_line_order(self):
        from exp_framework import cli
        import argparse
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="cmd")
        ed = sub.add_parser("edit")
        edit_mod.add_edit_args(ed)
        a = p.parse_args(["edit", "x.json", "--set", "a=1", "--unset", "b", "--append", "c=2", "--set", "d=3"])
        self.assertEqual(a.ops, [("set", "a=1"), ("unset", "b"), ("append", "c=2"), ("set", "d=3")])
        self.assertTrue(callable(cli.main))

    def test_o_and_i_are_mutually_exclusive(self):
        import argparse
        p = argparse.ArgumentParser()
        edit_mod.add_edit_args(p)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            p.parse_args(["x.json", "--set", "a=1", "-o", "y.json", "-i"])


class EndToEndThroughCliTest(unittest.TestCase):
    """真正走 `cli.main` 的参数解析，而不是直接调函数：-o / -i / --json / 多个 --set 的顺序 / diff 的退出码。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_cli_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "base.json"
        self.base.write_text(edit_mod.dump(BASE), encoding="utf-8")

    def cli(self, *argv):
        from exp_framework import cli
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return rc, out.getvalue(), err.getvalue()

    def test_edit_with_output_then_diff_reports_exactly_the_edit(self):
        o = self.tmp / "new.json"
        rc, out, _ = self.cli("edit", str(self.base), "--set", "zram.multi_pages_bypass=1", "--set", "rounds=3", "-o", str(o))
        self.assertEqual(rc, 0, out)
        rc, out, _ = self.cli("diff", str(self.base), str(o))
        self.assertEqual(rc, 1)
        self.assertIn("共 2 处差异", out)
        self.assertEqual(self.cli("diff", str(o), str(o))[0], 0)

    def test_in_place_through_the_cli(self):
        rc, _, _ = self.cli("edit", str(self.base), "--set", "zram.multi_pages_bypass=1", "-i")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(self.base.read_text())["config"]["zram"]["multi_pages_bypass"], 1)

    def test_without_o_or_i_nothing_is_written(self):
        before = self.base.read_text()
        rc, out, _ = self.cli("edit", str(self.base), "--set", "rounds=2")
        self.assertEqual((rc, self.base.read_text()), (0, before))
        self.assertIn("未写出（预览）", out)

    def test_json_through_the_cli(self):
        rc, out, _ = self.cli("edit", str(self.base), "--set", "rounds=2", "--json")
        d = json.loads(out)
        self.assertEqual((rc, d["ok"], d["written"]), (0, True, False))

    def test_force_overwrites_through_the_cli(self):
        o = self.tmp / "o.json"
        o.write_text("OLD")
        self.assertEqual(self.cli("edit", str(self.base), "--set", "rounds=2", "-o", str(o))[0], 2)
        self.assertEqual(self.cli("edit", str(self.base), "--set", "rounds=2", "-o", str(o), "--force")[0], 0)

    def test_no_operation_is_reported_through_the_cli(self):
        rc, _, err = self.cli("edit", str(self.base))
        self.assertEqual(rc, 2)
        self.assertIn("没有任何操作", err)


class ShippedTemplatesTest(unittest.TestCase):
    def test_a_no_op_round_trip_of_every_shipped_template_changes_nothing(self):
        """edit 读 -> 写不应悄悄改模板：对每份模板做一次“设成原值”，差异必须为空。"""
        import glob
        n = 0
        for f in sorted(glob.glob(str(ROOT / "tests" / "fixtures" / "configs" / "*.json"))):
            d = json.loads(Path(f).read_text(encoding="utf-8"))
            if not isinstance(d.get("config"), dict) or "backend" not in d["config"]:
                continue
            n += 1
            same = cp.set_value(d, "config.exp_ctx.platform", d["config"]["exp_ctx"]["platform"])
            self.assertEqual(cp.diff(d, same), [], Path(f).name)
        self.assertGreaterEqual(n, 5)


if __name__ == "__main__":
    unittest.main()
