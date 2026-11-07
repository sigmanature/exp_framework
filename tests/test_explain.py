"""expf explain：目录、详情、到字段的路径、歧义与拼错、--json、默认值来源、通用规则、未声明标注、命令行入口。"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework import explain  # noqa: E402
from exp_framework.experiment import schema  # noqa: E402


def run(*argv):
    from exp_framework import cli
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


class CatalogTest(unittest.TestCase):
    def test_lists_every_core_key_and_every_registered_plugin(self):
        names = {n for _, items in explain.catalog() for n, _ in items}
        self.assertTrue(set(schema.keys()) <= names)
        from exp_framework.experiment.experiment import REGISTRY
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        from exp_framework.transport import TRANSPORT_REGISTRY
        for reg in (REGISTRY, PLATFORM_REGISTRY, TRANSPORT_REGISTRY):
            self.assertTrue(set(reg) <= names, set(reg) - names)
        self.assertIn("vmstat", names)

    def test_every_catalog_row_has_a_one_line_description(self):
        """目录里不能有空描述——有就说明那个插件没写 description，正是要补的。"""
        self.assertEqual([(t, n) for t, items in explain.catalog() for n, d in items if not d], [])

    def test_no_argument_prints_the_catalog_and_succeeds(self):
        rc, out, _ = run("explain")
        self.assertEqual(rc, 0)
        for s in ("配置文件顶层键:", "config 里的键:", "采样器", "后端:", "平台:", "传输:", "sysctl_nodes", "ssh"):
            self.assertIn(s, out)


class EntryTest(unittest.TestCase):
    def test_core_key_with_item_fields(self):
        e = explain.entry("sysctl_nodes")
        self.assertEqual((e["kind"], e["path"]), ("core", "config.sysctl_nodes"))
        names = [r["name"] for r in e["fields"]]
        self.assertEqual(names, ["param", "path", "expected", "description", "patch"])
        self.assertTrue(all(r["description"] for r in e["fields"]))
        self.assertTrue(next(r for r in e["fields"] if r["name"] == "expected")["required"])
        self.assertIn("不还原", e["notes"][0])

    def test_sampler_shows_the_effective_default_and_which_layer_it_came_from(self):
        e = explain.entry("vmstat")
        keys = next(r for r in e["fields"] if r["name"] == "keys")
        self.assertEqual(keys["type"], "array")
        self.assertGreater(len(keys["default"]), 100, "这是 default_sample_config.json 里的真实默认键表")
        self.assertEqual(keys["default_source"], "config/default_sample_config.json")

    def test_array_params_carry_the_replace_not_append_rule_once(self):
        e = explain.entry("vmstat")
        self.assertEqual(len([n for n in e["notes"] if n == explain.ARRAY_RULE]), 1, "通用规则只写一条")
        self.assertTrue(any("extra_keys" in n and "追加" in n for n in e["notes"]), "有 extra_keys 的采样器要指向它")
        self.assertFalse(any("整表替换" in n for n in explain.entry("ssh").get("notes", [])), "没有数组参数的不该带这条")
        # 采样器里也一样：buddyinfo 只有 interval_s，没有数组参数，不该被吓到
        self.assertEqual([r["name"] for r in explain.entry("buddyinfo")["fields"]], ["interval_s"])
        self.assertNotIn("notes", explain.entry("buddyinfo"))

    def test_two_classes_sharing_one_key_are_both_mentioned(self):
        impl = dict(explain.entry("vmstat")["facts"])["实现"]
        self.assertIn("vmstat_snapshot", impl)
        self.assertIn("vmstat（周期采样）", impl)

    def test_platform_facts(self):
        e = explain.entry("linux")
        facts = dict(e["facts"])
        self.assertEqual(facts["目标系统"], "linux")
        self.assertEqual(facts["支持的传输"], "ssh、local（默认 ssh）")
        self.assertEqual(facts["支持重启"], "是")
        self.assertIn("cpu_governor", [r["name"] for r in e["fields"]])
        self.assertEqual(next(r for r in e["fields"] if r["name"] == "cpu_governor")["default"], "performance")

    def test_transport_params_and_scratch_dir(self):
        e = explain.entry("ssh")
        self.assertIn("password_file", [r["name"] for r in e["fields"]])
        self.assertEqual(dict(e["facts"])["设备侧暂存目录"], "/tmp")

    def test_a_backend_without_params_is_marked_undeclared_not_hidden(self):
        e = explain.entry("frag_ab")
        self.assertFalse(e["declared"])
        self.assertIn("未声明", e["notes"][0])
        self.assertEqual(dict(e["facts"])["目标系统"], "android")

    def test_packaged_backend_reads_its_manifest(self):
        e = explain.entry("readahead")
        self.assertTrue(e["declared"])
        self.assertIn("rounds", [r["name"] for r in e["fields"]])
        self.assertEqual(dict(e["facts"])["运行位置"], "设备侧")

    def test_container_keys_list_their_choices(self):
        for key, expect in (("platform", "linux"), ("transport", "ssh"), ("backend", "idle"), ("sample_config", "vmstat")):
            with self.subTest(key=key):
                self.assertIn(expect, [n for n, _ in explain.entry(key)["choices"]])

    def test_cycle_sample_is_described_even_though_it_is_not_an_optional_sampler(self):
        e = explain.entry("cycle_sample")
        self.assertEqual(e["path"], "sample_config.cycle_sample")
        self.assertEqual([r["name"] for r in e["fields"]], ["interval_s"])


class PathTest(unittest.TestCase):
    def test_dotted_paths_to_a_field(self):
        for q, name in (("zram.disksize", "zram.disksize"), ("config.zram.disksize", "zram.disksize"),
                        ("sample_config.vmstat.keys", "vmstat.keys"), ("vmstat.keys", "vmstat.keys"),
                        ("ssh.port", "ssh.port"), ("linux.no_turbo", "linux.no_turbo"),
                        ("sysctl_nodes.expected", "sysctl_nodes.expected")):
            with self.subTest(q=q):
                e = explain.entry(q)
                self.assertEqual((e["kind"], e["name"]), ("field", name))
                self.assertTrue(e["description"])

    def test_array_field_gets_the_rule(self):
        self.assertIn("整表替换", explain.entry("vmstat.keys")["notes"][0])

    def test_unknown_field_suggests_the_close_one_and_lists_the_declared(self):
        with self.assertRaises(explain.ExplainError) as ctx:
            explain.entry("vmstat.kes")
        self.assertIn("是不是 keys", str(ctx.exception))
        self.assertIn("已声明", str(ctx.exception))

    def test_field_of_something_that_has_no_fields(self):
        with self.assertRaises(explain.ExplainError) as ctx:
            explain.entry("frag_ab.pattern")
        self.assertIn("没有可查的字段", str(ctx.exception))


class ErrorsTest(unittest.TestCase):
    def test_unknown_name_gets_suggestions(self):
        with self.assertRaises(explain.ExplainError) as ctx:
            explain.entry("sysctl_node")
        self.assertIn("是不是", str(ctx.exception))
        self.assertIn("sysctl_nodes", str(ctx.exception))

    def test_an_ambiguous_name_asks_for_a_kind_prefix_and_the_prefix_resolves_it(self):
        from exp_framework.experiment.experiment import REGISTRY
        REGISTRY["vmstat"] = REGISTRY["idle"]          # 临时造一个同名：一个后端也叫 vmstat
        try:
            with self.assertRaises(explain.ExplainError) as ctx:
                explain.entry("vmstat")
            self.assertIn("sampler:vmstat", str(ctx.exception))
            self.assertIn("backend:vmstat", str(ctx.exception))
            self.assertEqual(explain.entry("sampler:vmstat")["kind"], "sampler")
            self.assertEqual(explain.entry("backend:vmstat")["kind"], "backend")
        finally:
            REGISTRY.pop("vmstat", None)

    def test_wrong_kind_prefix(self):
        with self.assertRaises(explain.ExplainError):
            explain.entry("backend:ssh")

    def test_empty(self):
        with self.assertRaises(explain.ExplainError):
            explain.entry("  ")


class CommandTest(unittest.TestCase):
    def test_text_output_is_plain_without_markdown_markers(self):
        rc, out, _ = run("explain", "zram")
        self.assertEqual(rc, 0)
        self.assertNotIn("**", out)
        self.assertIn("唯一所有者", out)
        self.assertIn("disksize", out)

    def test_json_output_is_one_parseable_document(self):
        rc, out, _ = run("explain", "linux", "--json")
        self.assertEqual(rc, 0)
        d = json.loads(out)
        self.assertEqual((d["kind"], d["name"]), ("platform", "linux"))
        self.assertIn("cpu_governor", [r["name"] for r in d["fields"]])

    def test_json_catalog(self):
        rc, out, _ = run("explain", "--json")
        d = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertIn("vmstat", [i["name"] for g in d["catalog"] for i in g["items"]])

    def test_failure_exit_code_and_message_on_stderr(self):
        rc, out, err = run("explain", "nosuch")
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("查不到 'nosuch'", err)

    def test_it_never_touches_a_device_or_binds_a_transport(self):
        from exp_framework import transport
        transport.unbind()
        rc, _, _ = run("explain", "linux")
        self.assertEqual(rc, 0)
        self.assertEqual(transport._BOUND, {})


if __name__ == "__main__":
    unittest.main()
