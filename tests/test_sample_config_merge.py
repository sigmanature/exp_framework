"""采样配置合并：三层默认值 + "键存在即启用" + 周期源间隔优先级。

组装模型：采样器声明的默认值 < default_sample_config.json < 实验 config。
默认层从不决定开关——没列出的采样器一律关闭。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.experiment import config as cfgmod  # noqa: E402
from exp_framework.experiment.config import (load_default_sample_config,  # noqa: E402
                                             resolve_sample_config,
                                             sampler_config_keys)
from exp_framework.experiment.sampler import (SAMPLER_REGISTRY, Sampler,  # noqa: E402
                                              register_sampler)

SAMPLER_KEYS = ["tasktime", "trace", "simpleperf", "lock_stat", "vmstat",
                "power", "buddyinfo", "counters", "cpufreq", "drop_caches",
                "fragmem", "migref", "pagetypeinfo", "patch_hits",
                "patch_hits_end", "thermal"]


def _has_key(obj, key) -> bool:
    if isinstance(obj, dict):
        return key in obj or any(_has_key(v, key) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_key(v, key) for v in obj)
    return False


class DefaultLayerTest(unittest.TestCase):
    def setUp(self):
        self.tpl = load_default_sample_config()

    def test_default_layer_never_decides_on_off(self):
        """默认层只放参数默认值：全文不得出现任何 enabled。"""
        self.assertFalse(_has_key(self.tpl, "enabled"))

    def test_no_legacy_probe_list(self):
        self.assertNotIn("probes", self.tpl.get("cycle_sample", {}))
        self.assertFalse(_has_key(self.tpl, "probes"))

    def test_vmstat_keys_default(self):
        keys = self.tpl["vmstat"]["keys"]
        self.assertGreaterEqual(len(keys), 200)
        for k in ("allocstall_normal", "pgsteal_order2_kswapd", "kswapd_order2_iters_b16_inf"):
            self.assertIn(k, keys)

    def test_counters_keys_default(self):
        keys = self.tpl["counters"]["keys"]
        self.assertIn("anon_fault_fallback", keys)
        self.assertEqual(len(keys), 17)

    def test_engine_default_interval(self):
        self.assertEqual(self.tpl["cycle_sample"], {"interval_s": 60})

    def test_every_sampler_key_is_known(self):
        known = set(sampler_config_keys())
        for k in self.tpl:
            if k in ("name", "cycle_sample"):      # name = 标题（非采样器）；cycle_sample = 引擎段
                continue
            self.assertIn(k, known, f"默认层里的 {k} 不是已注册采样器（写错了名字就会被悄悄忽略）")

    def test_no_underscore_keys_left_in_the_default_layer(self):
        """旧约定“下划线开头 = 元数据”已废（标题键是 name）。留着只会让写错的键被当元数据放过。"""
        self.assertEqual([k for k in self.tpl if k.startswith("_")], [])


class SelectionTest(unittest.TestCase):
    def test_empty_config_enables_nothing(self):
        m = resolve_sample_config({})
        self.assertEqual(sorted(k for k in m if k not in ("enabled", "cycle_sample")),
                         sorted(SAMPLER_KEYS))
        for k in SAMPLER_KEYS:
            self.assertIs(m[k]["enabled"], False, k)

    def test_none_config_is_empty_config(self):
        self.assertEqual(resolve_sample_config(None), resolve_sample_config({}))

    def test_presence_enables_and_params_come_from_default_layer(self):
        m = resolve_sample_config({"vmstat": {}, "buddyinfo": {}})
        self.assertTrue(m["vmstat"]["enabled"])
        self.assertGreaterEqual(len(m["vmstat"]["keys"]), 200)
        self.assertEqual(m["buddyinfo"], {"interval_s": 30, "enabled": True})
        self.assertFalse(m["thermal"]["enabled"])

    def test_explicit_false_turns_off_but_keeps_other_params(self):
        m = resolve_sample_config({"buddyinfo": {"enabled": False, "interval_s": 3}})
        self.assertEqual(m["buddyinfo"], {"interval_s": 3, "enabled": False})

    def test_listing_a_non_dict_value_is_still_listed(self):
        m = resolve_sample_config({"power": None})
        self.assertTrue(m["power"]["enabled"])

    def test_tasktime_params_are_not_touched_by_engine_interval(self):
        m = resolve_sample_config({"tasktime": {"procs": ["a"]},
                                   "cycle_sample": {"interval_s": 5}})
        self.assertEqual(m["tasktime"]["interval_s"], 2)      # tasktime 自己的参数
        self.assertEqual(m["tasktime"]["procs"], ["a"])

    def test_master_switch(self):
        self.assertTrue(resolve_sample_config({})["enabled"])
        self.assertFalse(resolve_sample_config({"enabled": False})["enabled"])

    def test_unknown_keys_are_kept_not_silently_dropped(self):
        m = resolve_sample_config({"vmstatt": {"x": 1}})
        self.assertEqual(m["vmstatt"], {"x": 1})

    def test_user_key_order_comes_first_in_merged_config(self):
        m = resolve_sample_config({"fragmem": {}, "patch_hits": {}})
        keys = [k for k in m if k in SAMPLER_KEYS]
        self.assertEqual(keys[:2], ["fragmem", "patch_hits"])


class IntervalPrecedenceTest(unittest.TestCase):
    """周期源间隔：用户显式 > 用户设的 cycle_sample.interval_s > 默认层 > 引擎默认。"""

    def test_user_explicit_wins(self):
        m = resolve_sample_config({"buddyinfo": {"interval_s": 3},
                                   "cycle_sample": {"interval_s": 20}})
        self.assertEqual(m["buddyinfo"]["interval_s"], 3)

    def test_user_global_beats_default_layer_for_listed_sources(self):
        m = resolve_sample_config({"buddyinfo": {}, "cycle_sample": {"interval_s": 20}})
        self.assertEqual(m["buddyinfo"]["interval_s"], 20)        # 默认层是 30

    def test_default_layer_used_without_user_global(self):
        m = resolve_sample_config({"buddyinfo": {}, "thermal": {}})
        self.assertEqual((m["buddyinfo"]["interval_s"], m["thermal"]["interval_s"]), (30, 10))

    def test_source_without_default_inherits_engine_interval_at_runtime(self):
        m = resolve_sample_config({"vmstat": {}})
        self.assertNotIn("interval_s", m["vmstat"])               # 由引擎用 cycle_sample.interval_s 兜底
        self.assertEqual(m["cycle_sample"]["interval_s"], 60)

    def test_global_does_not_touch_unlisted_samplers(self):
        m = resolve_sample_config({"cycle_sample": {"interval_s": 20}})
        self.assertEqual(m["buddyinfo"]["interval_s"], 30)

    def test_global_not_applied_to_sources_without_an_interval_param(self):
        m = resolve_sample_config({"migref": {}, "cycle_sample": {"interval_s": 20}})
        self.assertNotIn("interval_s", m["migref"])


class ThreeLayerTest(unittest.TestCase):
    """采样器声明 < 默认文件 < 实验 config。"""

    def setUp(self):
        patcher = mock.patch.dict(SAMPLER_REGISTRY, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        class Fake(Sampler):
            name = config_key = "fake"
            periodic = True

            @classmethod
            def param_defaults(cls):
                return {"a": "decl", "b": "decl", "c": "decl", "nest": {"x": 1, "y": 1}}

            @classmethod
            def param_names(cls):
                return frozenset({"a", "b", "c", "interval_s", "nest"})

            def start(self): ...
            def stop(self): ...
        register_sampler(Fake)

    def resolve(self, file_layer, user):
        tpl = {"cycle_sample": {"interval_s": 60}, "fake": file_layer}
        with mock.patch.object(cfgmod, "load_default_sample_config", return_value=tpl), \
                mock.patch.object(cfgmod, "sampler_config_keys",
                                  return_value={"fake": [SAMPLER_REGISTRY["fake"]]}):
            return resolve_sample_config(user)["fake"]

    def test_layers_override_in_order(self):
        got = self.resolve({"b": "file", "c": "file"}, {"fake": {"c": "user"}})
        self.assertEqual((got["a"], got["b"], got["c"]), ("decl", "file", "user"))

    def test_nested_dicts_merge_by_field(self):
        got = self.resolve({"nest": {"y": 2}}, {"fake": {"nest": {"z": 3}}})
        self.assertEqual(got["nest"], {"x": 1, "y": 2, "z": 3})

    def test_lists_replace_wholesale(self):
        got = self.resolve({"a": [1, 2, 3]}, {"fake": {"a": [9]}})
        self.assertEqual(got["a"], [9])


class AuditabilityTest(unittest.TestCase):
    def test_resolved_config_is_json_serialisable_for_the_manifest(self):
        json.dumps(resolve_sample_config({"vmstat": {}, "migref": {}}))

    def test_resolved_config_records_every_sampler_enabled_flag(self):
        m = resolve_sample_config({"vmstat": {}})
        flags = {k: m[k]["enabled"] for k in SAMPLER_KEYS}
        self.assertEqual([k for k, v in flags.items() if v], ["vmstat"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
