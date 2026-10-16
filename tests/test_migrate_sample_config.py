"""scripts/migrate_sample_config.py：旧格式 → 新格式迁移与等价性核对。

夹具 tests/fixtures/legacy_configs/ 是从仓库里**迁移前的真实旧配置**原样拷来的
（覆盖 migref/patch_hits/fragmem/drop_caches、trace 显式关闭、只有 domain、madvise 后端、
cvd 平台、总开关关闭等真实形态；真实配置里 simpleperf/lock_stat 都是 enabled:false，
其 enabled:true 的情形由合成用例覆盖）。核对器本身也要被测试：人为破坏迁移结果必须被抓到。
"""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
spec = importlib.util.spec_from_file_location(
    "migrate_sample_config", ROOT / "scripts" / "migrate_sample_config.py")
m = importlib.util.module_from_spec(spec)
sys.modules["migrate_sample_config"] = m
spec.loader.exec_module(m)

FIXTURES = ROOT / "tests" / "fixtures" / "legacy_configs"
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8-sig"))


def _old(sample_config=None, backend="memstress", ctx=None, **conf):
    """合成的最小旧配置。"""
    c = {"exp_ctx": {"exp_name": "t", "platform": "pixel"} if ctx is None else ctx,
         "backend": {"name": backend, "config": {}}}
    c.update(conf)
    return {"config": c, "sample_config": sample_config if sample_config is not None else {}}


def _probe(name, **extra):
    return dict(m.CUSTOM_DEFS[name], enabled=True, **extra)


class RealFixturesTest(unittest.TestCase):
    def test_fixtures_exist_and_are_all_legacy(self):
        files = sorted(FIXTURES.glob("*.json"))
        self.assertGreaterEqual(len(files), 7)
        for f in files:
            self.assertNotEqual(json.loads(f.read_text("utf-8-sig")).get("config_version"), 2, f.name)

    def test_every_fixture_migrates_equivalently_and_validates(self):
        for f in sorted(FIXTURES.glob("*.json")):
            with self.subTest(fixture=f.name):
                old = _load(f.name)
                new, _ = m.migrate_config(old)
                self.assertEqual(m.verify_equivalent(old, new), [])
                validate_config(new)
                self.assertEqual(new["config_version"], 2)
                self.assertEqual(list(new)[0], "config_version")

    LEGACY_TOP = {"_template", "serial", "start_host_ts", "end_host_ts", "status",
                  "packages_resolved", "samples", "sample_errors"}

    def test_migration_only_drops_the_known_legacy_top_level_keys(self):
        """迁移后顶层键的变化只能是：_template→name、删 serial/运行结果占位键、加 config_version。
        防止脚本以后悄悄吞掉别的顶层键（比如 delay）。"""
        for f in sorted(FIXTURES.glob("*.json")):
            with self.subTest(fixture=f.name):
                old = _load(f.name)
                new, notes = m.migrate_config(old)
                lost = set(old) - set(new) - self.LEGACY_TOP
                self.assertEqual(lost, set(), f"意外丢了顶层键 {lost}")
                gained = set(new) - set(old)
                self.assertTrue(gained <= {"config_version", "name"}, gained)
                if "_template" in old:
                    self.assertEqual(new["name"], old["_template"], "标题内容必须原样保留")
                    self.assertNotIn("_template", new)
                self.assertFalse(set(new) & (self.LEGACY_TOP - {"_template"} | {"_template"}))

    def test_a_delay_key_survives_migration(self):
        old = _load("kswapd_order3_abr3_ab0.json")
        old["delay"] = "40m"
        new, _ = m.migrate_config(old)
        self.assertEqual(new["delay"], "40m")
        validate_config(new)

    def test_runtime_key_with_real_data_is_refused_not_silently_dropped(self):
        old = _load("kswapd_order3_abr3_ab0.json")
        old["samples"] = 1234                      # 真实数据，不是空占位
        with self.assertRaisesRegex(m.MigrationError, "samples.*真实数据"):
            m.migrate_config(old)

    def test_migrated_output_is_stable_json_text(self):
        old = _load("kswapd_order3_abr3_ab0.json")
        new, _ = m.migrate_config(old)
        text = json.dumps(new, ensure_ascii=False, indent=2) + "\n"
        self.assertEqual(json.loads(text), new)

    def test_migrating_twice_is_refused(self):
        new, _ = m.migrate_config(_load("kswapd_order3_abr3_ab0.json"))
        with self.assertRaisesRegex(m.MigrationError, "已是新格式"):
            m.migrate_config(new)

    def test_real_sample_hidden_defaults_are_made_explicit(self):
        """旧配置没写 counters/power，但旧默认会悄悄开着 → 迁移显式写出，观测内容不变。"""
        old = _load("kswapd_order3_abr3_ab0.json")
        self.assertNotIn("counters", json.dumps(old["sample_config"]))
        new, notes = m.migrate_config(old)
        sc = new["sample_config"]
        self.assertIn("counters", sc)
        self.assertIn("power", sc)
        self.assertTrue(any("counters(旧默认开)" in n for n in notes))
        self.assertTrue(any("power(旧默认开)" in n for n in notes))

    def test_real_sample_custom_probes_become_packages_in_original_order(self):
        old = _load("kswapd_order3_abr3_ab0.json")
        order = [p["name"] for p in old["sample_config"]["cycle_sample"]["probes"]]
        new, _ = m.migrate_config(old)
        pk = [k for k in new["sample_config"] if k in ("drop_caches", "patch_hits", "fragmem")]
        self.assertEqual(pk, ["drop_caches", "patch_hits", "fragmem"])
        self.assertLess(order.index("drop_caches"), order.index("fragmem_start"))
        for k in pk:
            self.assertEqual(new["sample_config"][k], {})

    def test_master_switch_off_does_not_materialise_defaults(self):
        old = _load("cvd_prepare_only.json")
        self.assertIs(old["sample_config"]["enabled"], False)
        new, _ = m.migrate_config(old)
        self.assertEqual(new["sample_config"], {"enabled": False})

    def test_cvd_platform_is_flattened_and_identity_kept(self):
        old = _load("cvd_prepare_only.json")
        new, _ = m.migrate_config(old)
        self.assertEqual(new["config"]["exp_ctx"]["platform"], "cvd")
        self.assertEqual(new["config"]["platform"], old["config"]["platform"]["config"])
        self.assertNotIn("name", new["config"]["platform"])


class PlatformMigrationTest(unittest.TestCase):
    def test_memstress_shim_is_written_out_explicitly(self):
        new, notes = m.migrate_config(_old(backend="memstress"))
        self.assertEqual(new["config"]["platform"], {"cooldown": True, "lock_freq": True})
        self.assertTrue(any("旧 shim 显式化" in n for n in notes))

    def test_other_backends_get_the_old_false_false_settings(self):
        new, _ = m.migrate_config(_old(backend="madvise_pagout"))
        self.assertEqual(new["config"]["platform"], {"cooldown": False, "lock_freq": False})

    def test_domain_only_becomes_platform_and_domain_is_removed(self):
        new, notes = m.migrate_config(_old(ctx={"exp_name": "t", "domain": "pixel"}))
        self.assertEqual(new["config"]["exp_ctx"], {"exp_name": "t", "platform": "pixel"})
        self.assertIn("-exp_ctx.domain", notes)

    def test_missing_exp_ctx_platform_defaults_to_pixel_explicitly(self):
        new, _ = m.migrate_config(_old(ctx={"exp_name": "t"}))
        self.assertEqual(new["config"]["exp_ctx"]["platform"], "pixel")

    def test_queue_platform_and_platform_axis_must_agree(self):
        old = _old(platform={"name": "cvd", "config": {}},
                   ctx={"exp_name": "t", "platform": "pixel"})
        with self.assertRaisesRegex(m.MigrationError, "不一致"):
            m.migrate_config(old)

    def test_other_config_fields_are_untouched(self):
        old = _old(rounds=3, sysctl_nodes=[{"param": "a", "path": "/p", "expected": "1"}],
                   precondition={"mode": "once", "restart": True})
        new, _ = m.migrate_config(old)
        for k in ("rounds", "sysctl_nodes", "precondition", "backend"):
            self.assertEqual(new["config"][k], old["config"][k])


class SamplerMigrationTest(unittest.TestCase):
    def mig(self, sample_config, **kw):
        old = _old(sample_config, **kw)
        new, notes = m.migrate_config(old)
        self.assertEqual(m.verify_equivalent(old, new), [], notes)
        validate_config(new)
        return new["sample_config"], notes

    def test_empty_sample_config_materialises_all_old_defaults(self):
        sc, notes = self.mig({})
        self.assertEqual(sorted(sc), ["counters", "power", "vmstat"])

    def test_explicit_vmstat_interval_and_global_interval(self):
        sc, _ = self.mig({"cycle_sample": {"interval_s": 20, "probes": [
            {"name": "vmstat", "enabled": True},
            {"name": "buddyinfo", "enabled": True, "interval_s": 5}]}})
        self.assertEqual(sc["buddyinfo"], {"interval_s": 5})
        self.assertEqual(sc["vmstat"], {})
        self.assertEqual(sc["cycle_sample"], {"interval_s": 20})

    def test_thermal_keys_cols_override_is_kept(self):
        sc, _ = self.mig({"cycle_sample": {"probes": [
            {"name": "thermal", "enabled": True, "keys": ["thermal_zone0"], "cols": ["t0"]}]}})
        self.assertEqual(sc["thermal"], {"keys": ["thermal_zone0"], "cols": ["t0"]})

    def test_tasktime_with_procs_kept_empty_dropped_explicit_off_kept(self):
        sc, notes = self.mig({"tasktime": {"procs": ["kswapd0"], "strict": False}})
        self.assertEqual(sc["tasktime"], {"procs": ["kswapd0"], "strict": False})
        sc, notes = self.mig({"tasktime": {"procs": [], "interval_s": 2}})
        self.assertNotIn("tasktime", sc)
        self.assertTrue(any("-tasktime" in n for n in notes))
        sc, _ = self.mig({"tasktime": {"enabled": False, "procs": ["a"]}})
        self.assertEqual(sc["tasktime"], {"enabled": False, "procs": ["a"]})

    def test_trace_same_rules(self):
        caps = [{"name": "main", "events": ["vmscan:x"]}]
        sc, _ = self.mig({"trace": {"captures": caps}})
        self.assertEqual(sc["trace"], {"captures": caps})
        sc, _ = self.mig({"trace": {"enabled": False, "captures": caps}})
        self.assertEqual(sc["trace"], {"enabled": False, "captures": caps})
        sc, _ = self.mig({"trace": {"captures": []}})
        self.assertNotIn("trace", sc)

    def test_simpleperf_and_lock_stat_enabled_flag_becomes_presence(self):
        sc, _ = self.mig({"simpleperf": {"enabled": True, "target": "kswapd0"},
                          "lock_stat": {"enabled": True}})
        self.assertEqual(sc["simpleperf"], {"target": "kswapd0"})
        self.assertEqual(sc["lock_stat"], {})
        sc, _ = self.mig({"simpleperf": {"enabled": False, "target": "x"},
                          "lock_stat": {"enabled": False}})
        self.assertEqual(sc["simpleperf"], {"enabled": False, "target": "x"})
        self.assertEqual(sc["lock_stat"], {"enabled": False})
        sc, _ = self.mig({"lock_stat": {}})
        self.assertNotIn("lock_stat", sc)           # 旧语义默认关

    def test_power_odpm_folds_into_presence(self):
        sc, _ = self.mig({"power": {"odpm": True}})
        self.assertEqual(sc["power"], {})
        sc, _ = self.mig({"power": {"odpm": False}})
        self.assertEqual(sc["power"], {"enabled": False})

    def test_all_custom_packages_roundtrip(self):
        probes = ["migref_on", "migref_events", "migref_watch", "migref_status",
                  "patch_hits_start", "patch_hits_stop", "patch_hits",
                  "drop_caches", "fragmem_start", "fragmem_stop"]
        sc, _ = self.mig({"cycle_sample": {"probes": [_probe(n) for n in probes]}})
        self.assertEqual([k for k in sc if k in ("migref", "patch_hits", "patch_hits_end",
                                                  "drop_caches", "fragmem")],
                         ["migref", "patch_hits", "patch_hits_end", "drop_caches", "fragmem"])

    # ---- 无法安全迁移的必须拒绝，而不是猜 ----
    def refuse(self, sample_config, pattern):
        with self.assertRaisesRegex(m.MigrationError, pattern):
            m.migrate_config(_old(sample_config))

    def test_partial_package_is_refused(self):
        self.refuse({"cycle_sample": {"probes": [_probe("patch_hits_start")]}}, "只出现了部分")
        self.refuse({"cycle_sample": {"probes": [_probe("fragmem_start")]}}, "只出现了部分")

    def test_unknown_custom_probe_is_refused(self):
        self.refuse({"cycle_sample": {"probes": [
            {"name": "my_probe", "kind": "cmd", "stage": "stop", "cmd": "x", "out": "o"}]}},
            "未识别的自定义 probe")

    def test_custom_probe_with_modified_definition_is_refused(self):
        p = _probe("drop_caches")
        p["cmd"] = "echo 1 > /proc/sys/vm/drop_caches"
        self.refuse({"cycle_sample": {"probes": [p]}}, "定义与包清单不一致")

    def test_builtin_probe_overriding_its_declaration_is_refused(self):
        self.refuse({"cycle_sample": {"probes": [
            {"name": "vmstat", "enabled": True, "path": "/proc/meminfo"}]}}, "改写了声明字段")

    def test_explicitly_disabled_custom_probe_is_refused(self):
        p = _probe("migref_on")
        p["enabled"] = False
        self.refuse({"cycle_sample": {"probes": [p]}}, "enabled:false")

    def test_vmstat_probe_off_but_snapshot_always_on_is_refused(self):
        self.refuse({"cycle_sample": {"probes": [{"name": "vmstat", "enabled": False}]}},
                    "vmstat")

    def test_unknown_sample_config_key_is_refused(self):
        self.refuse({"mystery": {}}, "未识别的键")


class VerifierCatchesBreakageTest(unittest.TestCase):
    """核对器自己要被验证：对正确的迁移结果做破坏，必须报不等价。"""

    def setUp(self):
        self.old = _load("frag_ab_16k_community_mthp0_1min_5r.json")
        self.new, _ = m.migrate_config(self.old)
        self.assertEqual(m.verify_equivalent(self.old, self.new), [])

    def broken(self, mutate):
        n = copy.deepcopy(self.new)
        mutate(n)
        return m.verify_equivalent(self.old, n)

    def test_extra_sampler(self):
        self.assertTrue(self.broken(lambda n: n["sample_config"].__setitem__("thermal", {})))

    def test_missing_default_on_samplers(self):
        for key in ("counters", "power", "vmstat"):
            with self.subTest(key=key):
                self.assertTrue(self.broken(lambda n, k=key: n["sample_config"].pop(k)))

    def test_wrong_package(self):
        def swap(n):
            n["sample_config"].pop("migref")
            n["sample_config"]["drop_caches"] = {}
        self.assertTrue(self.broken(swap))

    def test_changed_intervals(self):
        self.assertTrue(self.broken(lambda n: n["sample_config"]["buddyinfo"].__setitem__("interval_s", 99)))
        self.assertTrue(self.broken(lambda n: n["sample_config"]["cycle_sample"].__setitem__("interval_s", 99)))

    def test_platform_identity_and_settings(self):
        self.assertTrue(self.broken(lambda n: n["config"]["exp_ctx"].__setitem__("platform", "cvd")))
        self.assertTrue(self.broken(lambda n: n["config"].pop("platform", None)))

    def test_backend_and_master_switch(self):
        self.assertTrue(self.broken(lambda n: n["config"]["backend"]["config"].__setitem__("x", 1)))
        self.assertTrue(self.broken(lambda n: n["sample_config"].__setitem__("enabled", False)))

    def test_cmd_order_is_semantic(self):
        old = _old({"cycle_sample": {"probes": [_probe("drop_caches"), _probe("patch_hits_start"),
                                                _probe("patch_hits_stop"), _probe("fragmem_start"),
                                                _probe("fragmem_stop")]}})
        new, _ = m.migrate_config(old)
        self.assertEqual(m.verify_equivalent(old, new), [])
        sc = new["sample_config"]
        swapped = {"fragmem": sc["fragmem"], "patch_hits": sc["patch_hits"],
                   **{k: v for k, v in sc.items() if k not in ("fragmem", "patch_hits")}}
        new["sample_config"] = swapped
        self.assertTrue(m.verify_equivalent(old, new), "fragmem 先于 patch_hits 会改变基线读数时机，必须报不等价")

    def test_tool_samplers_parameters_checked(self):
        old = _old({"tasktime": {"procs": ["kswapd0"], "strict": False},
                    "simpleperf": {"enabled": True, "target": "kswapd0", "event": "cpu-clock:k"}})
        new, _ = m.migrate_config(old)
        self.assertEqual(m.verify_equivalent(old, new), [])
        n = copy.deepcopy(new); n["sample_config"]["tasktime"]["procs"] = ["other"]
        self.assertTrue(m.verify_equivalent(old, n))
        n = copy.deepcopy(new); n["sample_config"]["simpleperf"]["event"] = "x"
        self.assertTrue(m.verify_equivalent(old, n))


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_migrate_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def put(self, name, obj):
        (self.tmp / name).write_text(json.dumps(obj), encoding="utf-8")
        return self.tmp / name

    def test_dry_run_changes_nothing(self):
        p = self.put("a.json", _old({}))
        before = p.read_text()
        rc, out, _ = self.run_cli(str(self.tmp))
        self.assertEqual(rc, 0)
        self.assertEqual(p.read_text(), before)
        self.assertIn("未加 --write", out)

    def test_write_migrates_and_second_run_skips(self):
        p = self.put("a.json", _old({}))
        self.assertEqual(self.run_cli("--write", str(self.tmp))[0], 0)
        self.assertEqual(json.loads(p.read_text())["config_version"], 2)
        rc, out, _ = self.run_cli(str(self.tmp))
        self.assertEqual(rc, 0)
        self.assertIn("跳过 1", out)

    def test_one_failure_blocks_every_write(self):
        good = self.put("good.json", _old({}))
        self.put("bad.json", _old({"mystery": {}}))
        before = good.read_text()
        rc, _, err = self.run_cli("--write", str(self.tmp))
        self.assertEqual(rc, 1)
        self.assertEqual(good.read_text(), before, "有失败项时一个文件都不能写")
        self.assertIn("bad.json", err)
        self.assertIn("一个文件都不写", err)

    def test_non_config_json_and_broken_json_are_handled(self):
        self.put("notconfig.json", {"hello": 1})
        (self.tmp / "broken.json").write_text("{", encoding="utf-8")
        rc, out, err = self.run_cli(str(self.tmp))
        self.assertEqual(rc, 1)                      # 解析失败要报，不静默
        self.assertIn("broken.json", err)
        self.assertIn("跳过  notconfig.json", out)


class RepoConfigsAreMigratedTest(unittest.TestCase):
    """仓库 config/ 下所有实验配置：必须是新格式且通过校验（防止有人放进旧格式文件）。"""

    def test_every_repo_config_is_version_2_and_valid(self):
        checked = 0
        for f in sorted((ROOT / "config").glob("*.json")):
            d = json.loads(f.read_text("utf-8-sig"))
            if "default_sample_config" in f.name:
                continue
            if not isinstance(d.get("config"), dict):
                continue
            with self.subTest(config=f.name):
                self.assertEqual(d.get("config_version"), 2)
                try:
                    validate_config(d)
                except ConfigError as exc:
                    self.fail(str(exc))
                checked += 1
        self.assertGreaterEqual(checked, 100)

    def test_legacy_template_is_frozen_and_distinct_from_default_layer(self):
        legacy = json.loads(m.LEGACY_TEMPLATE.read_text("utf-8"))
        self.assertIn("probes", legacy["cycle_sample"])
        default = json.loads((ROOT / "config" / "default_sample_config.json").read_text("utf-8"))
        self.assertNotIn("probes", default.get("cycle_sample", {}))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class PlatformFieldMigrationTest(unittest.TestCase):
    """旧格式迁移的产物必须直接合法：平台自己的设置从 exp_ctx 搬进 config.platform，死键被删，0/1 → 布尔。"""

    def _legacy(self, **ctx):
        return {"_template": "t", "config": {
            "exp_ctx": {"domain": "pixel", "platform": "pixel", "exp_name": "e", **ctx},
            "backend": {"name": "prepare_only", "config": {}},
            "counters": ["a"], "interval_s": 60}, "sample_config": {}}

    def test_vendor_boot_fields_move_from_exp_ctx_to_platform_unchanged(self):
        new, notes = m.migrate_config(self._legacy(vendor_boot_dist_dir="/d", vendor_boot_dir="/o"))
        self.assertEqual(new["config"]["platform"]["vendor_boot_dist_dir"], "/d")
        self.assertEqual(new["config"]["platform"]["vendor_boot_dir"], "/o")
        self.assertNotIn("vendor_boot_dist_dir", new["config"]["exp_ctx"])
        self.assertEqual(m.verify_equivalent(self._legacy(vendor_boot_dist_dir="/d", vendor_boot_dir="/o"), new), [])
        validate_config(new)

    def test_dead_config_keys_are_dropped_and_the_result_validates(self):
        new, _ = m.migrate_config(self._legacy())
        self.assertNotIn("counters", new["config"])
        self.assertNotIn("interval_s", new["config"])
        validate_config(new)

    def test_equivalence_check_still_catches_a_tampered_platform_field(self):
        old = self._legacy(vendor_boot_dist_dir="/d")
        new, _ = m.migrate_config(old)
        new["config"]["platform"]["vendor_boot_dist_dir"] = "/other"
        self.assertTrue(any("vendor_boot_dist_dir" in d for d in m.verify_equivalent(old, new)))
