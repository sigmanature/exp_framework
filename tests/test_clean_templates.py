"""scripts/clean_templates.py：模板遗留键清理（_template→name、删无作用的顶层 serial 与运行结果占位键）。
写盘脚本，重点守住：拒绝路径不写盘、幂等、其余内容逐字不变。"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

spec = importlib.util.spec_from_file_location("clean_templates", ROOT / "scripts" / "clean_templates.py")
ct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ct)

BASE = {"config_version": 2, "_template": "我的模板", "serial": "S1", "start_host_ts": None,
        "end_host_ts": None, "status": "pending", "packages_resolved": {}, "samples": None,
        "sample_errors": None,
        "config": {"exp_ctx": {"exp_name": "t", "platform": "pixel"},
                   "backend": {"name": "prepare_only", "config": {}}},
        "sample_config": {"vmstat": {}}}


class CleanTest(unittest.TestCase):
    def test_title_is_renamed_in_place_and_legacy_keys_removed(self):
        new, notes, refuse = ct.clean(dict(BASE))
        self.assertEqual(refuse, [])
        self.assertEqual(list(new)[:2], ["config_version", "name"], "name 取代 _template 的位置")
        self.assertEqual(new["name"], "我的模板")
        self.assertEqual(set(new), {"config_version", "name", "config", "sample_config"})
        self.assertEqual(new["config"], BASE["config"])
        self.assertEqual(new["sample_config"], BASE["sample_config"])

    def test_every_placeholder_value_form_is_removable(self):
        for k in ct.RUNTIME_KEYS:
            for v in (None, "pending", {}, [], 0, ""):
                with self.subTest(key=k, value=v):
                    _, _, refuse = ct.clean({"config": {}, k: v})
                    self.assertEqual(refuse, [])

    def test_runtime_key_with_real_data_is_refused_and_kept(self):
        for k, v in (("samples", 12), ("status", "finished"), ("packages_resolved", {"a.b": 1}),
                     ("start_host_ts", 1790000000)):
            with self.subTest(key=k):
                new, _, refuse = ct.clean({"config": {}, k: v})
                self.assertTrue(refuse and k in refuse[0])
                self.assertEqual(new[k], v, "拒绝时不能把数据丢掉")

    def test_title_and_name_both_present_is_refused(self):
        _, _, refuse = ct.clean({"_template": "a", "name": "b", "config": {}})
        self.assertTrue(refuse and "无法判断" in refuse[0])

    def test_unknown_keys_and_delay_are_left_alone(self):
        new, _, _ = ct.clean({"delay": "5m", "config": {}, "weird": 1})
        self.assertEqual(new["delay"], "5m")
        self.assertEqual(new["weird"], 1, "清理只处理已知遗留键；未知键交给校验器报错，不是这里悄悄删")

    def test_equivalence_check_catches_any_other_change(self):
        new, _, _ = ct.clean(dict(BASE))
        self.assertEqual(ct.equivalent(BASE, new), [])
        new["config"] = {"tampered": True}
        self.assertTrue(ct.equivalent(BASE, new))
        new2, _, _ = ct.clean(dict(BASE))
        new2["name"] = "改了标题"
        self.assertTrue(any("name" in d for d in ct.equivalent(BASE, new2)))


class ConfigLevelCleaningTest(unittest.TestCase):
    """config 层的规整：删死键、平台自己的设置从 exp_ctx 搬进 platform、布尔声明的 0/1 → 布尔。"""

    def _cfg(self, plat_name="pixel", **conf):
        return {"config_version": 2, "config": {
            "exp_ctx": {"exp_name": "t", "platform": plat_name}, "backend": {"name": "prepare_only", "config": {}}, **conf},
            "sample_config": {}}

    def test_dead_config_keys_are_removed(self):
        new, notes, refuse = ct.clean(self._cfg(counters=["a"], interval_s=60))
        self.assertNotIn("counters", new["config"])
        self.assertNotIn("interval_s", new["config"])
        self.assertEqual(refuse, [])
        self.assertEqual(sum("删死键" in n for n in notes), 2)

    def test_vendor_boot_fields_move_and_values_are_preserved(self):
        old = self._cfg()
        old["config"]["exp_ctx"].update(vendor_boot_dist_dir="/d", vendor_boot_dir="/o")
        new, notes, refuse = ct.clean(old)
        self.assertEqual(new["config"]["platform"], {"vendor_boot_dist_dir": "/d", "vendor_boot_dir": "/o"})
        self.assertEqual(new["config"]["exp_ctx"], {"exp_name": "t", "platform": "pixel"})
        self.assertEqual(ct.equivalent(old, new), [])

    def test_moving_merges_into_an_existing_platform_block(self):
        old = self._cfg()
        old["config"]["platform"] = {"cooldown": True}
        old["config"]["exp_ctx"]["vendor_boot_dist_dir"] = "/d"
        new, _, _ = ct.clean(old)
        self.assertEqual(new["config"]["platform"], {"cooldown": True, "vendor_boot_dist_dir": "/d"})

    def test_conflicting_values_are_refused_not_overwritten(self):
        old = self._cfg()
        old["config"]["platform"] = {"vendor_boot_dist_dir": "/A"}
        old["config"]["exp_ctx"]["vendor_boot_dist_dir"] = "/B"
        new, _, refuse = ct.clean(old)
        self.assertTrue(refuse and "无法判断以谁为准" in refuse[0])
        self.assertEqual(new["config"]["platform"]["vendor_boot_dist_dir"], "/A", "拒绝时不动已有的值")

    def test_integer_flags_become_booleans_only_for_declared_boolean_settings(self):
        old = self._cfg("cvd", platform={"home": "/h", "run_dir": "/r", "adb_root_required": 1,
                                                "cid": 1, "port": 0})
        new, notes, _ = ct.clean(old)
        pl = new["config"]["platform"]
        self.assertIs(pl["adb_root_required"], True)
        self.assertEqual(pl["cid"], 1, "整数类型的设置（cid）即使值是 1 也不能被当成布尔")
        self.assertEqual(pl["port"], 0)
        self.assertIs(type(pl["cid"]), int)
        self.assertEqual(ct.equivalent(old, new), [])

    def test_equivalence_catches_a_tampered_moved_value(self):
        old = self._cfg()
        old["config"]["exp_ctx"]["vendor_boot_dist_dir"] = "/d"
        new, _, _ = ct.clean(old)
        new["config"]["platform"]["vendor_boot_dist_dir"] = "/other"
        self.assertTrue(ct.equivalent(old, new))

    def test_equivalence_catches_any_unrelated_config_change(self):
        old = self._cfg(rounds=3)
        new, _, _ = ct.clean(old)
        new["config"]["rounds"] = 4
        self.assertTrue(ct.equivalent(old, new))

    def test_second_pass_is_a_noop(self):
        old = self._cfg(counters=[], interval_s=1)
        old["config"]["exp_ctx"]["vendor_boot_dir"] = "/o"
        once, _, _ = ct.clean(old)
        twice, notes, _ = ct.clean(once)
        self.assertEqual(once, twice)
        self.assertEqual(notes, [])


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clean_tpl_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def put(self, name, obj):
        p = self.tmp / name
        p.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return p

    def test_dry_run_writes_nothing(self):
        p = self.put("a.json", BASE)
        before = p.read_text(encoding="utf-8")
        self.assertEqual(ct.main([str(self.tmp)]), 0)
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_write_then_idempotent(self):
        p = self.put("a.json", BASE)
        self.assertEqual(ct.main([str(self.tmp), "--write"]), 0)
        after = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(after["name"], "我的模板")
        self.assertNotIn("_template", after)
        text = p.read_text(encoding="utf-8")
        self.assertEqual(ct.main([str(self.tmp), "--write"]), 0)
        self.assertEqual(p.read_text(encoding="utf-8"), text, "第二次不应再改任何字节")

    def test_one_bad_file_blocks_every_write(self):
        good = self.put("good.json", BASE)
        bad = self.put("bad.json", {**BASE, "samples": 99})          # 真实数据 → 拒绝
        g0, b0 = good.read_text(encoding="utf-8"), bad.read_text(encoding="utf-8")
        self.assertEqual(ct.main([str(self.tmp), "--write"]), 1)
        self.assertEqual(good.read_text(encoding="utf-8"), g0, "有任何一个文件被拒绝，整体不写盘")
        self.assertEqual(bad.read_text(encoding="utf-8"), b0)

    def test_invalid_after_cleaning_blocks_write(self):
        broken = json.loads(json.dumps(BASE))
        broken["config"]["backend"]["name"] = "no_such_backend"
        p = self.put("x.json", broken)
        before = p.read_text(encoding="utf-8")
        self.assertEqual(ct.main([str(self.tmp), "--write"]), 1)
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_default_sample_config_only_gets_the_title_rename(self):
        d = {"_template": "默认层", "cycle_sample": {"interval_s": 60}, "vmstat": {"interval_s": 10}}
        p = self.put("default_sample_config.json", d)
        self.assertEqual(ct.main([str(self.tmp), "--write"]), 0)
        after = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(after, {"name": "默认层", "cycle_sample": {"interval_s": 60}, "vmstat": {"interval_s": 10}})

    def test_repo_templates_are_already_clean(self):
        """仓库里的模板必须是干净的：新增模板带回遗留键会立刻被这条抓住。"""
        files = [f for f in (ROOT / "config").glob("*.json")]
        self.assertGreater(len(files), 100)
        for f in files:
            d = json.loads(f.read_text(encoding="utf-8"))
            with self.subTest(template=f.name):
                self.assertFalse(set(d) & ({"_template", "serial"} | set(ct.RUNTIME_KEYS)),
                                 f"{f.name} 还带着遗留键：运行 scripts/clean_templates.py --write")


if __name__ == "__main__":
    unittest.main()
