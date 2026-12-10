"""manifest.py：清单加载/校验/发现/参数校验/source→probe。

重点守住的约定：空清单=全默认；入口按约定推断且歧义/缺失报错不猜；未知字段报错；
params 未声明则透传；发现时单个坏包不拖垮其他包且错误不静默。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.experiment import manifest as mf  # noqa: E402
from exp_framework.experiment.manifest import ManifestError  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="expf_manifest_"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def pkg(self, name, manifest=None, kind="sampler", files=("run.sh",), root=None):
        """建包目录。manifest=None 表示不写清单文件；str 原样写；dict 转 JSON。"""
        d = Path(root or self.root) / name
        d.mkdir(parents=True, exist_ok=True)
        for f in files:
            (d / f).write_text("#!/bin/sh\n", encoding="utf-8")
            (d / f).chmod(0o755)
        if manifest is not None:
            text = manifest if isinstance(manifest, str) else json.dumps(manifest)
            (d / f"{kind}.json").write_text(text, encoding="utf-8")
        return d

    def load(self, name, manifest, kind="sampler", **kw):
        return mf.load_manifest(self.pkg(name, manifest, kind, **kw), kind)


class ParseTextTest(unittest.TestCase):
    def test_empty_variants_are_empty_object(self):
        for text in ("", "   ", "\n\t\n", "{}", " { } "):
            with self.subTest(text=text):
                self.assertEqual(mf.parse_text(text), {})

    def test_non_object_and_bad_json_rejected(self):
        for text in ("[]", "1", '"x"', "{", "{'a':1}"):
            with self.subTest(text=text), self.assertRaises(ManifestError):
                mf.parse_text(text, "w")

    def test_error_message_names_the_file(self):
        with self.assertRaisesRegex(ManifestError, "my/path"):
            mf.parse_text("{", "my/path")


class EmptyManifestTest(Base):
    def test_empty_file_means_all_defaults(self):
        m = self.load("hello", "")
        self.assertEqual((m.kind, m.name, m.runs_on), ("sampler", "hello", "device"))
        self.assertEqual(m.description, "hello")       # 缺省 = 目录名
        self.assertIsNone(m.params)                    # 未声明 = 透传
        self.assertEqual(m.sources, [])
        self.assertEqual(m.entry, (self.root / "hello" / "run.sh").resolve())

    def test_empty_object_equals_empty_file(self):
        a = self.load("a", "{}")
        b = self.load("b", "")
        self.assertEqual((a.runs_on, a.params, a.sources),
                         (b.runs_on, b.params, b.sources))

    def test_backend_empty_manifest_too(self):
        m = self.load("bench", "", kind="backend")
        self.assertEqual(m.kind, "backend")
        self.assertEqual(m.entry.name, "run.sh")

    def test_missing_manifest_file_is_not_a_package(self):
        d = self.pkg("nomanifest", None)
        with self.assertRaisesRegex(ManifestError, "清单文件不存在"):
            mf.load_manifest(d, "sampler")


class EntryInferenceTest(Base):
    def test_same_name_file_wins_when_alone(self):
        m = self.load("taskime", "", files=("taskime", "README.md"))
        self.assertEqual(m.entry.name, "taskime")

    def test_run_sh_when_no_same_name_file(self):
        m = self.load("x", "{}", files=("run.sh", "helper.sh"))
        self.assertEqual(m.entry.name, "run.sh")

    def test_both_candidates_is_ambiguous_error(self):
        with self.assertRaisesRegex(ManifestError, "歧义"):
            self.load("x", "{}", files=("x", "run.sh"))

    def test_no_candidate_error_lists_what_to_do(self):
        with self.assertRaisesRegex(ManifestError, "无法推断入口.*run.sh"):
            self.load("x", "{}", files=("helper.sh",))

    def test_declared_entry_used_and_must_exist(self):
        m = self.load("x", {"entry": "tool.sh"}, files=("tool.sh", "run.sh"))
        self.assertEqual(m.entry.name, "tool.sh")
        with self.assertRaisesRegex(ManifestError, "文件不存在"):
            self.load("y", {"entry": "nope.sh"})

    def test_entry_cannot_escape_package_dir(self):
        self.pkg("outside", None, files=("evil.sh",))
        with self.assertRaisesRegex(ManifestError, "越出"):
            self.load("x", {"entry": "../outside/evil.sh"})


class TopLevelFieldsTest(Base):
    def test_unknown_field_rejected_with_suggestion(self):
        with self.assertRaisesRegex(ManifestError, r"未知字段 'runs_onn'.*runs_on"):
            self.load("x", {"runs_onn": "host"})

    def test_x_prefix_and_schema_keys_allowed(self):
        m = self.load("x", {"$schema": "../manifest.schema.json", "schema": 1,
                            "x-owner": "me", "x-note": {"a": 1}})
        self.assertEqual(m.name, "x")

    def test_schema_version_must_match(self):
        with self.assertRaisesRegex(ManifestError, "schema 版本"):
            self.load("x", {"schema": 2})

    def test_runs_on_validated(self):
        self.assertEqual(self.load("a", {"runs_on": "host"}).runs_on, "host")
        with self.assertRaisesRegex(ManifestError, "runs_on"):
            self.load("b", {"runs_on": "cloud"})

    def test_description_must_be_string(self):
        with self.assertRaisesRegex(ManifestError, "description"):
            self.load("x", {"description": 3})

    def test_sampler_rejects_backend_only_fields_and_vice_versa(self):
        with self.assertRaisesRegex(ManifestError, "未知字段 'prepare'"):
            self.load("x", {"prepare": "run.sh"})
        with self.assertRaisesRegex(ManifestError, "未知字段 'source'"):
            self.load("y", {"source": {"cmd": "x", "stage": "stop", "output": "o"}},
                      kind="backend")

    def test_entry_and_source_mutually_exclusive(self):
        with self.assertRaisesRegex(ManifestError, "互斥"):
            self.load("x", {"entry": "run.sh",
                            "source": {"cmd": "x", "stage": "stop", "output": "o"}})

    def test_backend_prepare_cleanup_hooks_resolved(self):
        m = self.load("b", {"prepare": "prep.sh", "cleanup": "clean.sh"},
                      kind="backend", files=("run.sh", "prep.sh", "clean.sh"))
        self.assertEqual((m.prepare.name, m.cleanup.name), ("prep.sh", "clean.sh"))
        with self.assertRaisesRegex(ManifestError, "文件不存在"):
            self.load("c", {"prepare": "missing.sh"}, kind="backend")

    def test_requires_os_is_a_nonempty_string_array(self):
        self.assertIsNone(self.load("a", {}).requires_os)
        self.assertEqual(self.load("b", {"requires_os": ["android"]}).requires_os,
                         ("android",))
        for i, bad in enumerate(("android", [], [""], [1])):
            with self.subTest(bad=bad), self.assertRaisesRegex(ManifestError, "requires_os"):
                self.load(f"e{i}", {"requires_os": bad})


class ParamsTest(Base):
    def test_type_inferred_from_default(self):
        m = self.load("x", {"params": {
            "n": {"default": 3}, "f": {"default": 0.5}, "s": {"default": "a"},
            "b": {"default": True}, "l": {"default": [1, 2]}}})
        self.assertEqual({k: v["type"] for k, v in m.params.items()},
                         {"n": "integer", "f": "number", "s": "string",
                          "b": "boolean", "l": "array"})

    def test_bool_is_not_integer(self):
        m = self.load("x", {"params": {"b": {"default": False}}})
        self.assertEqual(m.params["b"]["type"], "boolean")

    def test_missing_type_and_default_rejected(self):
        with self.assertRaisesRegex(ManifestError, "必须写 type"):
            self.load("x", {"params": {"a": {"description": "d"}}})

    def test_empty_array_default_needs_no_type_when_explicit(self):
        m = self.load("x", {"params": {"keys": {"type": "array", "items": {"type": "string"}}}})
        self.assertEqual(m.params["keys"]["items"], {"type": "string"})

    def test_bad_type_name_rejected(self):
        with self.assertRaisesRegex(ManifestError, "type 必须是"):
            self.load("x", {"params": {"a": {"type": "list[str]"}}})

    def test_items_only_for_array_and_must_be_scalar(self):
        with self.assertRaisesRegex(ManifestError, "items 只能用于"):
            self.load("a", {"params": {"a": {"type": "string", "items": {"type": "string"}}}})
        with self.assertRaisesRegex(ManifestError, "items.*type 必须是"):
            self.load("b", {"params": {"a": {"type": "array", "items": {"type": "array"}}}})

    def test_enum_rules(self):
        m = self.load("a", {"params": {"s": {"type": "string", "enum": ["x", "y"], "default": "x"}}})
        self.assertEqual(m.params["s"]["enum"], ["x", "y"])
        with self.assertRaisesRegex(ManifestError, "非空数组"):
            self.load("b", {"params": {"s": {"type": "string", "enum": []}}})
        with self.assertRaisesRegex(ManifestError, "不是 string"):
            self.load("c", {"params": {"s": {"type": "string", "enum": ["x", 1]}}})
        with self.assertRaisesRegex(ManifestError, "items.enum"):
            self.load("d", {"params": {"a": {"type": "array", "enum": ["x"]}}})

    def test_default_must_satisfy_its_own_spec(self):
        with self.assertRaisesRegex(ManifestError, "不在候选"):
            self.load("a", {"params": {"s": {"type": "string", "enum": ["x"], "default": "z"}}})
        with self.assertRaisesRegex(ManifestError, "应为 integer"):
            self.load("b", {"params": {"n": {"type": "integer", "default": "3"}}})

    def test_unknown_param_field_rejected(self):
        with self.assertRaisesRegex(ManifestError, r"未知字段 'choices'.*enum"):
            self.load("x", {"params": {"a": {"type": "string", "choices": ["x"]}}})

    def test_flag_must_be_nonempty_string(self):
        with self.assertRaisesRegex(ManifestError, "flag"):
            self.load("x", {"params": {"a": {"type": "string", "flag": ""}}})

    def test_enabled_is_reserved(self):
        with self.assertRaisesRegex(ManifestError, "enabled"):
            self.load("x", {"params": {"enabled": {"type": "boolean"}}})

    def test_param_defaults(self):
        m = self.load("x", {"params": {"a": {"default": 1}, "b": {"type": "string"}}})
        self.assertEqual(mf.param_defaults(m), {"a": 1})
        self.assertEqual(mf.param_defaults(self.load("y", "")), {})


class ValidateValuesTest(Base):
    def setUp(self):
        super().setUp()
        self.m = self.load("x", {"params": {
            "interval_s": {"type": "integer", "default": 30},
            "size": {"type": "string", "enum": ["16kB", "64kB"]},
            "keys": {"type": "array", "items": {"type": "string"}},
            "mode": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
        }})

    def test_valid_values_no_errors(self):
        self.assertEqual(mf.validate_values(self.m, {
            "enabled": True, "interval_s": 5, "size": "64kB",
            "keys": ["a"], "mode": ["a", "b"]}), [])

    def test_undeclared_params_pass_through(self):
        free = self.load("free", "")
        self.assertEqual(mf.validate_values(free, {"anything": [1, {"a": 2}]}), [])

    def test_unknown_key_with_suggestion(self):
        errs = mf.validate_values(self.m, {"intreval_s": 5})
        self.assertEqual(len(errs), 1)
        self.assertIn("interval_s", errs[0])

    def test_type_and_enum_and_items_errors_all_reported(self):
        errs = mf.validate_values(self.m, {
            "interval_s": "5", "size": "4kB", "keys": "a", "mode": ["a", "z", 1]})
        text = "\n".join(errs)
        self.assertEqual(len(errs), 5, text)
        self.assertIn("interval_s", text)
        self.assertIn("'4kB'", text)
        self.assertIn("keys", text)
        self.assertIn("'z'", text)

    def test_int_not_accepted_for_boolean_and_bool_not_for_integer(self):
        self.assertTrue(mf.validate_values(self.m, {"interval_s": True}))
        self.assertTrue(mf.validate_values(self.m, {"enabled": 1}))


class SourceTest(Base):
    def src(self, source, params=None, **kw):
        body = {"source": source}
        if params is not None:
            body["params"] = params
        return self.load(kw.pop("name", "s"), body, **kw)

    def test_single_object_normalised_to_list(self):
        m = self.src({"read": "/proc/vmstat", "output": "v.csv"})
        self.assertEqual(len(m.sources), 1)
        self.assertEqual(m.sources[0]["format"], "kv")      # 缺省
        self.assertEqual(m.entry, None)

    def test_discriminator_exactly_one(self):
        with self.assertRaisesRegex(ManifestError, "必须且只能写一个"):
            self.src({"output": "o"})
        with self.assertRaisesRegex(ManifestError, "必须且只能写一个"):
            self.src({"read": "/a", "cmd": "b", "stage": "stop", "output": "o"}, name="t")

    def test_fields_checked_per_kind(self):
        with self.assertRaisesRegex(ManifestError, "未知字段 'stage'"):
            self.src({"read": "/a", "stage": "stop", "output": "o"})
        with self.assertRaisesRegex(ManifestError, "未知字段 'format'"):
            self.src({"stream": "/a", "format": "kv", "output": "o"}, name="t")

    def test_output_required_plain_filename_unique(self):
        with self.assertRaisesRegex(ManifestError, "output"):
            self.src({"read": "/a"})
        with self.assertRaisesRegex(ManifestError, "output"):
            self.src({"read": "/a", "output": "d/o.csv"}, name="t")
        with self.assertRaisesRegex(ManifestError, "output 重名"):
            self.src([{"read": "/a", "output": "o"}, {"stream": "/b", "output": "o"}],
                     name="u")

    def test_rows_needs_labels_and_kv_forbids_them(self):
        with self.assertRaisesRegex(ManifestError, "labels"):
            self.src({"read": "/a", "format": "rows", "output": "o"})
        with self.assertRaisesRegex(ManifestError, "labels 只能用于"):
            self.src({"read": "/a", "labels": ["zone"], "output": "o"}, name="t")
        with self.assertRaisesRegex(ManifestError, "format"):
            self.src({"read": "/a", "format": "csv", "output": "o"}, name="u")

    def test_cmd_needs_stage(self):
        with self.assertRaisesRegex(ManifestError, "stage"):
            self.src({"cmd": "echo hi", "output": "o"})
        with self.assertRaisesRegex(ManifestError, "stage"):
            self.src({"cmd": "echo hi", "stage": "middle", "output": "o"}, name="t")

    def test_empty_source_list_rejected(self):
        with self.assertRaisesRegex(ManifestError, "空数组"):
            self.src([])

    def test_placeholder_must_be_declared_with_dollar_hint(self):
        with self.assertRaisesRegex(ManifestError, r"\{size\}.*没有对应的 params.*\$\{size\}"):
            self.src({"read": "/x/{size}/y", "output": "o"})

    def test_key_placeholder_needs_keys_param_and_read_only(self):
        with self.assertRaisesRegex(ManifestError, "keys"):
            self.src({"read": "/x/{key}", "output": "o"}, name="a")
        with self.assertRaisesRegex(ManifestError, "只能用于 read"):
            self.src({"cmd": "cat {key}", "stage": "stop", "output": "o"},
                     params={"keys": {"type": "array"}}, name="b")

    def test_shell_dollar_braces_are_not_placeholders(self):
        m = self.src({"cmd": 'echo ${HOME} "{a b}" ; awk \'{print $1}\'',
                      "stage": "stop", "output": "o"})
        self.assertEqual(len(m.sources), 1)


class ToProbesTest(Base):
    def test_flat_kv_file(self):
        m = self.load("vmstat", {"source": {"read": "/proc/vmstat", "output": "vmstat_samples.csv"},
                                 "params": {"keys": {"type": "array"}, "interval_s": {"default": 60}}})
        p, = mf.to_probes(m, "vmstat", {"keys": ["a", "b"], "interval_s": 10})
        self.assertEqual(p, {"name": "vmstat", "enabled": True, "out": "vmstat_samples.csv",
                             "interval_s": 10, "kind": "file", "parse": "kv",
                             "path": "/proc/vmstat", "keys": ["a", "b"], "cols": ["a", "b"]})

    def test_files_kind_with_key_placeholder_and_param_substitution(self):
        m = self.load("thp", {"source": {
            "read": "/sys/kernel/mm/transparent_hugepage/hugepages-{size}/stats/{key}",
            "output": "raw_samples.csv"},
            "params": {"size": {"type": "string", "default": "16kB"},
                       "keys": {"type": "array"}, "cols": {"type": "array"}}})
        p, = mf.to_probes(m, "thp", {"size": "64kB", "keys": ["swpin"], "cols": ["c1"]})
        self.assertEqual(p["kind"], "files")
        self.assertEqual(p["path_template"],
                         "/sys/kernel/mm/transparent_hugepage/hugepages-64kB/stats/{key}")
        self.assertEqual((p["keys"], p["cols"]), (["swpin"], ["c1"]))

    def test_rows_file(self):
        m = self.load("buddyinfo", {"source": {"read": "/proc/buddyinfo", "format": "rows",
                                               "labels": ["zone"], "output": "b.csv"}})
        p, = mf.to_probes(m, "buddyinfo", {"interval_s": 5})
        self.assertEqual((p["kind"], p["parse"], p["label_keys"], p["interval_s"]),
                         ("file", "rows", ["zone"], 5))

    def test_cmd_and_stream_have_no_interval(self):
        m = self.load("migref", {"source": [
            {"cmd": "echo 1 > /sys/kernel/debug/migref/enabled", "stage": "start", "output": "on.txt"},
            {"stream": "/sys/kernel/debug/migref/events", "output": "ev.txt"},
            {"cmd": "cat /sys/kernel/debug/migref/status", "stage": "stop", "output": "st.txt"}]})
        probes = mf.to_probes(m, "migref", {})
        self.assertEqual([p["name"] for p in probes], ["migref_0", "migref_1", "migref_2"])
        self.assertEqual([p["kind"] for p in probes], ["cmd", "stream", "cmd"])
        self.assertEqual([p["stage"] for p in (probes[0], probes[2])], ["start", "stop"])
        self.assertTrue(all("interval_s" not in p for p in probes))
        self.assertEqual(probes[1]["path"], "/sys/kernel/debug/migref/events")

    def test_cmd_param_substitution(self):
        m = self.load("fragmem", {"source": {"cmd": "/data/local/tmp/fragmem --alloc-mb {alloc_mb} &",
                                             "stage": "start", "output": "f.txt"},
                                  "params": {"alloc_mb": {"type": "integer", "default": 4096}}})
        p, = mf.to_probes(m, "fragmem", {"alloc_mb": 512})
        self.assertEqual(p["cmd"], "/data/local/tmp/fragmem --alloc-mb 512 &")

    def test_missing_placeholder_value_is_an_error_not_silent(self):
        m = self.load("f", {"source": {"cmd": "x {n}", "stage": "start", "output": "o"},
                            "params": {"n": {"type": "integer"}}})
        with self.assertRaisesRegex(ManifestError, "没有取值"):
            mf.to_probes(m, "f", {})


class DiscoverTest(Base):
    def test_finds_packages_and_ignores_dirs_without_manifest(self):
        self.pkg("a", "")
        self.pkg("b", {"runs_on": "host"})
        self.pkg("scratch", None)
        found, errors = mf.discover("sampler", [self.root])
        self.assertEqual(sorted(found), ["a", "b"])
        self.assertEqual(errors, {})

    def test_broken_package_does_not_hide_the_others_and_error_is_reported(self):
        self.pkg("good", "")
        self.pkg("bad", {"nope": 1})
        found, errors = mf.discover("sampler", [self.root])
        self.assertEqual(list(found), ["good"])
        self.assertEqual(len(errors), 1)
        (path, msg), = errors.items()
        self.assertTrue(path.endswith("bad"))
        self.assertIn("未知字段 'nope'", msg)

    def test_duplicate_names_across_roots_are_errors_not_silent_override(self):
        other = Path(tempfile.mkdtemp(prefix="expf_manifest2_"))
        self.addCleanup(shutil.rmtree, other, True)
        self.pkg("dup", "")
        self.pkg("dup", "", root=other)
        self.pkg("solo", "")
        found, errors = mf.discover("sampler", [self.root, other])
        self.assertEqual(list(found), ["solo"])
        self.assertTrue(any("重名" in m for m in errors.values()))

    def test_missing_root_is_ignored(self):
        found, errors = mf.discover("sampler", [self.root / "nope"])
        self.assertEqual((found, errors), ({}, {}))

    def test_kind_selects_manifest_filename(self):
        self.pkg("a", "", kind="sampler")
        self.pkg("b", "", kind="backend")
        self.assertEqual(list(mf.discover("sampler", [self.root])[0]), ["a"])
        self.assertEqual(list(mf.discover("backend", [self.root])[0]), ["b"])

    def test_default_roots_order_and_env(self):
        import os
        old = os.environ.get("EXPF_PLUGIN_DIRS")
        os.environ["EXPF_PLUGIN_DIRS"] = f"{self.root}"
        try:
            roots = mf.default_roots("sampler")
        finally:
            if old is None:
                del os.environ["EXPF_PLUGIN_DIRS"]
            else:
                os.environ["EXPF_PLUGIN_DIRS"] = old
        self.assertEqual(roots[0].name, "samplers")
        from exp_framework.utils import xdg
        self.assertEqual(roots[1], xdg.config_home() / "samplers")
        self.assertEqual(roots[-1], self.root / "samplers")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class SharedParamsVocabularyTest(unittest.TestCase):
    """params 词汇由清单、Python 插件（采样器/后端/平台）共用：同一个 normalize_params / check_values。"""

    def test_shorthand_means_default_and_infers_the_type(self):
        got = mf.normalize_params({"interval_s": 5, "quiet": False, "name": "x", "ratio": 0.5, "keys": ["a"]}, "t")
        self.assertEqual(got["interval_s"], {"default": 5, "type": "integer"})
        self.assertEqual(got["quiet"], {"default": False, "type": "boolean"})
        self.assertEqual(got["name"]["type"], "string")
        self.assertEqual(got["ratio"]["type"], "number")
        self.assertEqual(got["keys"], {"default": ["a"], "type": "array"})

    def test_shorthand_rejects_null_and_bool_is_not_confused_with_int(self):
        with self.assertRaisesRegex(mf.ManifestError, "非 null 的默认值"):
            mf.normalize_params({"n": None}, "t")
        self.assertEqual(mf.normalize_params({"b": True}, "t")["b"]["type"], "boolean")

    def test_shorthand_in_a_real_manifest_file_validates_user_values(self):
        import json
        import shutil
        import tempfile
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        (d / "run.sh").write_text("#!/bin/sh\n")
        (d / "sampler.json").write_text(json.dumps({"params": {"interval_s": 5}}))
        m = mf.load_manifest(d, "sampler")
        self.assertEqual(mf.param_defaults(m), {"interval_s": 5})
        self.assertEqual(mf.validate_values(m, {"interval_s": 7}), [])
        self.assertTrue(mf.validate_values(m, {"interval_s": "7"}), "类型是从默认值推断出来的，字符串应被拒")

    def test_required_is_enforced_and_conflicts_with_default(self):
        params = mf.normalize_params({"target": {"type": "string", "required": True}, "n": 3}, "t")
        errs = mf.check_values(params, {"n": 4}, "t")
        self.assertTrue(any("缺少必填参数 ['target']" in e for e in errs), errs)
        self.assertEqual(mf.check_values(params, {"target": "x"}, "t"), [])
        with self.assertRaisesRegex(mf.ManifestError, "required 与 default 矛盾"):
            mf.normalize_params({"x": {"type": "integer", "required": True, "default": 1}}, "t")
        with self.assertRaisesRegex(mf.ManifestError, "required 必须是 true/false"):
            mf.normalize_params({"x": {"type": "integer", "required": "yes"}}, "t")

    def test_check_values_reports_typos_types_and_enums_together(self):
        params = mf.normalize_params({"mode": {"type": "string", "enum": ["a", "b"]}, "count": 3}, "p")
        errs = mf.check_values(params, {"mod": "a", "count": "x"}, "p")
        self.assertTrue(any("未知参数 'mod'" in e and "是不是 'mode'" in e for e in errs), errs)
        self.assertTrue(any("应为 integer" in e for e in errs), errs)
        self.assertTrue(any("不在候选" in e for e in mf.check_values(params, {"mode": "z"}, "p")))

    def test_enabled_is_only_legal_where_the_caller_allows_it(self):
        params = mf.normalize_params({"n": 1}, "t")
        self.assertTrue(mf.check_values(params, {"enabled": True}, "t"), "平台等不接受 enabled")
        self.assertEqual(mf.check_values(params, {"enabled": True}, "t", allow_enabled=True), [])
        with self.assertRaisesRegex(mf.ManifestError, "enabled"):
            mf.normalize_params({"enabled": {"type": "boolean"}}, "t")
