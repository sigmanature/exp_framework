"""config.vendor_hooks：解析 /proc/modules、校验、应用（调状态 → 写参数 → 回读，不还原）、只读检查、runner 顺序、modes。

设备用一个会“真的维护模块表和参数”的假传输 FakeKernel 模拟，所以能检查命令的形状、顺序和各条失败路径，
而不会在任何真实设备上 insmod / rmmod。
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exp_framework.platform  # noqa: E402,F401
from exp_framework import transport  # noqa: E402
from exp_framework.experiment import runner  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402
from exp_framework.transport import Transport  # noqa: E402
from exp_framework.utils import vendor_hook as vh  # noqa: E402

SER = "VH-DEV"

# 真机（小米 private_device，GKI 6.12）上 /proc/modules 的真实样子：[permanent] 在依赖列表字段里
REAL = """\
vendor_hook_a 61440 0 [permanent], Live 0x0000000000000000 (OE)
mem_hooks 28672 0 [permanent], Live 0x0000000000000000 (OE)
vendor_hook_b 57344 0 - Live 0x0000000000000000 (OE)
qcom_scmi_vendor 16384 1 - Live 0x0000000000000000
parent_mod 16384 0 child_mod, Live 0x0000000000000000
child_mod 16384 1 - Live 0x0000000000000000
"""


class FakeKernel(Transport):
    """模拟 /proc/modules、/sys/module/*/parameters、insmod、rmmod。命令形状由 vendor_hook 决定（本测试就是它的黄金样本）。"""
    name = "fakekernel"
    description = "test"

    def __init__(self):
        super().__init__({})
        self.cmds = []
        self.mods = {                      # name -> dict(refcnt, deps, permanent, params)
            "vendor_hook_b": dict(refcnt=0, deps=[], permanent=False, params={"refill_cpus": "(null)", "enable": "Y"}),
            "mem_hooks": dict(refcnt=0, deps=[], permanent=True, params={}),
            "busy_mod": dict(refcnt=2, deps=[], permanent=False, params={}),
            "parent_mod": dict(refcnt=0, deps=["child_mod"], permanent=False, params={}),
        }
        self.ko = {"/vendor_dlkm/lib/modules/vendor_hook_c.ko": ("vendor_hook_c", {"mode": "0", "debug": "N"})}
        self.readonly = set()              # "mod.param" 写不进去
        self.clamp = {}                    # "mod.param" -> 内核实际采用的值（写入成功但被改写/钳制）
        self.fail_rmmod = None
        self.fail_insmod = None
        self.lie = False                   # rmmod / insmod 返回 0，但模块表其实没变（设备在撒谎 / 异步卸载还没完成）

    def _proc_modules(self):
        lines = []
        for n, m in self.mods.items():
            deps = ",".join(m["deps"] + (["[permanent]"] if m["permanent"] else []))
            lines.append(f"{n} 16384 {m['refcnt']} {deps + ',' if deps else '-'} Live 0x0")
        return "\n".join(lines) + "\n"

    def run(self, serial, cmd, *, root=False, tty=False, timeout_s=30, stop_event=None):
        self.cmds.append((cmd, root))
        cp = lambda rc=0, out="", err="": subprocess.CompletedProcess(cmd, rc, out, err)   # noqa: E731
        if cmd == "cat /proc/modules":
            return cp(0, self._proc_modules())
        m = re.fullmatch(r"cat /sys/module/(\w+)/parameters/(\w+)", cmd)
        if m:
            mod = self.mods.get(m.group(1))
            if mod is None or m.group(2) not in mod["params"]:
                return cp(1, "", "No such file or directory")
            return cp(0, mod["params"][m.group(2)] + "\n")
        m = re.fullmatch(r"echo (.+) > /sys/module/(\w+)/parameters/(\w+)", cmd)
        if m:
            val, mod, p = shlex.split(m.group(1))[0], m.group(2), m.group(3)
            if mod not in self.mods or p not in self.mods[mod]["params"]:
                return cp(1, "", "No such file or directory")
            if f"{mod}.{p}" in self.readonly:
                return cp(1, "", "Permission denied")
            cur = self.mods[mod]["params"][p]
            val = self.clamp.get(f"{mod}.{p}", val)
            if cur in ("Y", "N"):                                  # bool 参数：读回 Y/N
                val = "Y" if val.lower() in ("1", "y", "true") else "N"
            self.mods[mod]["params"][p] = val
            return cp(0)
        m = re.fullmatch(r"rmmod (\w+)", cmd)
        if m:
            if self.fail_rmmod:
                return cp(1, "", self.fail_rmmod)
            if not self.lie:
                self.mods.pop(m.group(1), None)
            return cp(0)
        m = re.fullmatch(r"insmod (\S+)(?: (.*))?", cmd)
        if m:
            if self.fail_insmod:
                return cp(1, "", self.fail_insmod)
            path = shlex.split(m.group(1))[0]
            if path not in self.ko:
                return cp(1, "", "insmod: failed to load: No such file or directory")
            name, params = self.ko[path]
            if self.lie:
                return cp(0)
            params = dict(params)
            for tok in (m.group(2) or "").split():
                k, _, v = tok.partition("=")
                params[k] = v
            self.mods[name] = dict(refcnt=0, deps=[], permanent=False, params=params)
            return cp(0)
        return cp(127, "", f"unknown command: {cmd}")

    def push(self, *a, **k): raise NotImplementedError
    def pull(self, *a, **k): raise NotImplementedError
    def is_online(self, serial): return True
    def ensure_privilege(self, serial): pass

    def verbs(self):
        return [c.split()[0] for c, _ in self.cmds]


def _cfg(hooks=None, **conf):
    base = {"exp_ctx": {"exp_name": "t", "platform": "linux", "serial": SER},
            "backend": {"name": "idle", "config": {}}}
    if hooks is not None:
        base["vendor_hooks"] = hooks
    base.update(conf)
    return {"config_version": 2, "config": base, "sample_config": {"vmstat": {}}}


def _err(cfg):
    try:
        validate_config(cfg)
    except ConfigError as exc:
        return str(exc)
    return ""


class KernelCase(unittest.TestCase):
    def setUp(self):
        self.k = FakeKernel()
        transport.bind(SER, self.k)

    def rows(self, rows):
        return {r["param"]: r for r in rows}


# ======================================================================= /proc/modules

class ParseTest(unittest.TestCase):
    def test_real_device_lines(self):
        mods = vh.parse_proc_modules(REAL)
        self.assertEqual(set(mods), {"vendor_hook_a", "mem_hooks", "vendor_hook_b", "qcom_scmi_vendor", "parent_mod", "child_mod"})
        self.assertTrue(mods["mem_hooks"].permanent)
        self.assertEqual(mods["mem_hooks"].deps, ())
        self.assertFalse(mods["vendor_hook_b"].permanent)
        self.assertEqual((mods["vendor_hook_b"].refcnt, mods["vendor_hook_b"].deps), (0, ()))
        self.assertEqual(mods["qcom_scmi_vendor"].refcnt, 1)
        self.assertEqual(mods["parent_mod"].deps, ("child_mod",))
        self.assertTrue(all(m.live for m in mods.values()))

    def test_permanent_together_with_a_dependent(self):
        m = vh.parse_proc_modules("x 1 0 other,[permanent], Live 0x0\n")["x"]
        self.assertTrue(m.permanent)
        self.assertEqual(m.deps, ("other",))

    def test_garbage_and_crlf_and_unloading(self):
        mods = vh.parse_proc_modules("\r\nshort line\r\nok 1 - - Unloading 0x0\r\n")
        self.assertEqual(list(mods), ["ok"])
        self.assertIsNone(mods["ok"].refcnt)
        self.assertFalse(mods["ok"].live)
        self.assertEqual(vh.parse_proc_modules(""), {})


class MatchTest(unittest.TestCase):
    def test_bool_and_plain(self):
        for a, e in (("Y", "1"), ("Y", "true"), ("N", "0"), ("1", "Y"), ("0-3", "0-3"), ("5", "5")):
            self.assertTrue(vh._match(a, e), (a, e))
        for a, e in (("Y", "0"), ("N", "1"), ("0-3", "0-2"), ("5", "6")):
            self.assertFalse(vh._match(a, e), (a, e))


# ======================================================================= 校验

class ValidationTest(unittest.TestCase):
    def test_valid_configs(self):
        self.assertEqual(_err(_cfg()), "")
        self.assertEqual(_err(_cfg({})), "")
        self.assertEqual(_err(_cfg({"vendor_hook_b": {}})), "")                       # 全默认 = 要求已加载
        self.assertEqual(_err(_cfg({
            "vendor_hook_b": {"state": "loaded", "params": {"refill_cpus": "0-3", "n": 5, "on": True},
                           "ko": "/vendor_dlkm/lib/modules/vendor_hook_b.ko", "description": "绑核", "patch": "p/x.patch"},
            "vendor_hook_c": {"state": "unloaded", "description": "关掉"}})), "")

    def test_top_level_shape(self):
        self.assertIn("必须是以模块名为键的对象", _err(_cfg([{"module": "x"}])))
        self.assertIn("必须是以模块名为键的对象", _err(_cfg("vendor_hook_b")))
        self.assertIn("必须是对象", _err(_cfg({"vendor_hook_b": "loaded"})))

    def test_module_and_param_names_cannot_inject_shell(self):
        for bad in ("a b", "a;rm -rf /", "a-b", "a/b", "", "a$(id)", "../x", "a\nb"):
            with self.subTest(module=bad):
                self.assertIn("不合法", _err(_cfg({bad: {}})))
        for bad in ("p;x", "p q", "p/q", ""):
            with self.subTest(param=bad):
                self.assertIn("参数名", _err(_cfg({"m": {"params": {bad: 1}}})))

    def test_unknown_key_gets_a_suggestion(self):
        err = _err(_cfg({"m": {"stat": "loaded"}}))
        self.assertIn("未知键 'stat'", err)
        self.assertIn("是不是 'state'", err)

    def test_state_enum(self):
        self.assertIn("state 必须是 loaded / unloaded", _err(_cfg({"m": {"state": "on"}})))

    def test_params_shape_and_value_types(self):
        self.assertIn("params 必须是", _err(_cfg({"m": {"params": ["a"]}})))
        self.assertIn("必须是字符串 / 整数 / 布尔", _err(_cfg({"m": {"params": {"p": [1]}}})))
        self.assertIn("必须是字符串 / 整数 / 布尔", _err(_cfg({"m": {"params": {"p": 1.5}}})))
        self.assertIn("不能含换行", _err(_cfg({"m": {"params": {"p": "a\nb"}}})))

    def test_unloaded_with_params_is_a_mistake(self):
        err = _err(_cfg({"m": {"state": "unloaded", "params": {"p": 1}}}))
        self.assertIn("state=unloaded 时没有参数可写", err)
        self.assertEqual(_err(_cfg({"m": {"state": "unloaded", "params": {}}})), "")

    def test_ko_must_be_an_absolute_device_path(self):
        self.assertIn("ko 必须是设备上 .ko 文件的绝对路径", _err(_cfg({"m": {"ko": "mi.ko"}})))
        self.assertIn("ko 必须是设备上 .ko 文件的绝对路径", _err(_cfg({"m": {"ko": 5}})))

    def test_description_and_patch_must_be_strings(self):
        self.assertIn("description 必须是字符串", _err(_cfg({"m": {"description": 1}})))
        self.assertIn("patch 必须是字符串", _err(_cfg({"m": {"patch": ["a"]}})))

    def test_cannot_also_be_set_through_sysctl_nodes(self):
        nodes = [{"param": "refill", "path": "/sys/module/vendor_hook_b/parameters/refill_cpus", "expected": "0-3"}]
        err = _err(_cfg({"vendor_hook_b": {"params": {"refill_cpus": "0-3"}}}, sysctl_nodes=nodes))
        self.assertIn("config.vendor_hooks 与 sysctl_nodes 冲突", err)
        self.assertIn("vendor_hooks.vendor_hook_b.params.refill_cpus", err)
        # 另一个模块的参数节点、普通 sysctl 节点不受影响
        ok_nodes = [{"param": "x", "path": "/sys/module/other/parameters/p", "expected": "1"},
                    {"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60"}]
        self.assertEqual(_err(_cfg({"vendor_hook_b": {}}, sysctl_nodes=ok_nodes)), "")
        # 没配 vendor_hooks 时，老模板继续用 sysctl_nodes 写模块参数
        self.assertEqual(_err(_cfg(sysctl_nodes=nodes)), "")

    def test_top_level_key_is_known(self):
        self.assertNotIn("未知键 'vendor_hooks'", _err(_cfg({"m": {}})))


# ======================================================================= 应用

class ApplyTest(KernelCase):
    def test_params_are_written_and_read_back(self):
        hooks = {"vendor_hook_b": {"params": {"refill_cpus": "0-3", "enable": False}}}
        rows = self.rows(vh.apply(SER, hooks))
        self.assertTrue(all(r["ok"] for r in rows.values()), rows)
        self.assertEqual(rows["vendor_hook_b.refill_cpus"]["actual"], "0-3")
        self.assertEqual(rows["vendor_hook_b.enable"]["actual"], "N")           # False -> 写 0 -> 内核读回 N，仍算一致
        self.assertEqual(self.k.mods["vendor_hook_b"]["params"]["refill_cpus"], "0-3")
        self.assertNotIn("rmmod", self.k.verbs())
        self.assertNotIn("insmod", self.k.verbs())

    def test_every_command_runs_as_root(self):
        vh.apply(SER, {"vendor_hook_b": {"params": {"refill_cpus": "1"}}})
        self.assertTrue(self.k.cmds and all(root for _, root in self.k.cmds))

    def test_unloading_a_free_module(self):
        k = self.k
        k.mods["free"] = dict(refcnt=0, deps=[], permanent=False, params={})
        rows = self.rows(vh.apply(SER, {"free": {"state": "unloaded"}}))
        self.assertTrue(rows["free.state"]["ok"])
        self.assertEqual(rows["free.state"]["actual"], "unloaded")
        self.assertNotIn("free", k.mods)
        self.assertIn(("rmmod free", True), k.cmds)

    def test_unloading_something_already_gone_is_fine_and_runs_nothing(self):
        rows = vh.apply(SER, {"nonexistent": {"state": "unloaded"}})
        self.assertTrue(rows[0]["ok"])
        self.assertNotIn("rmmod", self.k.verbs())

    def test_permanent_module_is_refused_before_trying_rmmod(self):
        r = vh.apply(SER, {"mem_hooks": {"state": "unloaded"}})[0]
        self.assertFalse(r["ok"])
        self.assertIn("[permanent]", r["note"])
        self.assertIn("mem_hooks", self.k.mods)
        self.assertNotIn("rmmod", self.k.verbs(), "内核标了 permanent 就不该去试")

    def test_busy_and_depended_on_modules_are_refused(self):
        r = vh.apply(SER, {"busy_mod": {"state": "unloaded"}})[0]
        self.assertFalse(r["ok"])
        self.assertIn("引用计数 2", r["note"])
        r = vh.apply(SER, {"parent_mod": {"state": "unloaded"}})[0]
        self.assertFalse(r["ok"])
        self.assertIn("被其它模块依赖", r["note"])
        self.assertNotIn("rmmod", self.k.verbs())

    def test_rmmod_failure_is_reported_with_the_kernels_message(self):
        self.k.fail_rmmod = "rmmod: can't unload 'vendor_hook_b': Resource temporarily unavailable"
        r = vh.apply(SER, {"vendor_hook_b": {"state": "unloaded"}})[0]
        self.assertFalse(r["ok"])
        self.assertIn("rmmod 失败 rc=1", r["note"])
        self.assertIn("Resource temporarily unavailable", r["note"])
        self.assertIn("vendor_hook_b", self.k.mods)

    def test_a_command_that_returns_0_but_changed_nothing_is_still_a_failure(self):
        """以 /proc/modules 重新读回为准，而不是相信命令的返回码。"""
        self.k.lie = True
        self.k.mods["free"] = dict(refcnt=0, deps=[], permanent=False, params={})
        r = vh.apply(SER, {"free": {"state": "unloaded"}})[0]
        self.assertEqual((r["ok"], r["expected"], r["actual"]), (False, "unloaded", "loaded"))
        r = vh.apply(SER, {"vendor_hook_c": {"ko": "/vendor_dlkm/lib/modules/vendor_hook_c.ko"}})[0]
        self.assertEqual((r["ok"], r["expected"], r["actual"]), (False, "loaded", "unloaded"))

    def test_loading_with_a_ko_passes_params_on_the_command_line_and_verifies(self):
        hooks = {"vendor_hook_c": {"ko": "/vendor_dlkm/lib/modules/vendor_hook_c.ko", "params": {"mode": 2}}}
        rows = self.rows(vh.apply(SER, hooks))
        self.assertTrue(all(r["ok"] for r in rows.values()), rows)
        self.assertIn(("insmod /vendor_dlkm/lib/modules/vendor_hook_c.ko mode=2", True), self.k.cmds)
        self.assertEqual(self.k.mods["vendor_hook_c"]["params"]["mode"], "2")

    def test_loading_without_a_ko_says_so(self):
        r = vh.apply(SER, {"vendor_hook_c": {}})[0]
        self.assertFalse(r["ok"])
        self.assertIn("没写 ko", r["note"])
        self.assertNotIn("insmod", self.k.verbs())

    def test_insmod_failures(self):
        r = vh.apply(SER, {"vendor_hook_c": {"ko": "/nope.ko"}})[0]
        self.assertFalse(r["ok"])
        self.assertIn("insmod 失败", r["note"])
        self.assertIn("No such file", r["note"])

    def test_a_param_value_with_spaces_cannot_go_on_the_insmod_line(self):
        r = vh.apply(SER, {"vendor_hook_c": {"ko": "/vendor_dlkm/lib/modules/vendor_hook_c.ko", "params": {"mode": "a b"}}})[0]
        self.assertFalse(r["ok"])
        self.assertIn("含空白", r["note"])
        self.assertNotIn("insmod", self.k.verbs())

    def test_a_module_that_has_no_such_parameter(self):
        rows = vh.apply(SER, {"vendor_hook_b": {"params": {"typo_param": 1}}})
        bad = [r for r in rows if not r["ok"]]
        self.assertEqual([r["param"] for r in bad], ["vendor_hook_b.typo_param"])
        self.assertIn("没有参数 typo_param", bad[0]["note"])
        self.assertFalse([c for c, _ in self.k.cmds if c.startswith("echo")], "没有这个参数就不该写")

    def test_a_read_only_parameter_is_a_failure_not_a_silent_skip(self):
        self.k.readonly.add("vendor_hook_b.refill_cpus")
        bad = [r for r in vh.apply(SER, {"vendor_hook_b": {"params": {"refill_cpus": "0-3"}}}) if not r["ok"]]
        self.assertEqual(len(bad), 1)
        self.assertIn("写入失败", bad[0]["note"])
        self.assertIn("Permission denied", bad[0]["note"])

    def test_a_write_that_succeeds_but_is_not_what_the_kernel_adopted_is_a_failure(self):
        """echo 返回 0 不代表生效：内核可能钳制 / 忽略。以回读为准，这是整个“自检”的意义。"""
        self.k.clamp["vendor_hook_b.refill_cpus"] = "0-1"
        bad = [r for r in vh.apply(SER, {"vendor_hook_b": {"params": {"refill_cpus": "0-7"}}}) if not r["ok"]]
        self.assertEqual([(r["param"], r["expected"], r["actual"]) for r in bad], [("vendor_hook_b.refill_cpus", "0-7", "0-1")])

    def test_values_are_quoted_for_the_device_shell(self):
        self.k.mods["vendor_hook_b"]["params"]["name"] = "x"
        vh.apply(SER, {"vendor_hook_b": {"params": {"name": "a;touch /tmp/pwned"}}})
        echo = [c for c, _ in self.k.cmds if c.startswith("echo")][0]
        self.assertEqual(shlex.split(echo)[1], "a;touch /tmp/pwned")
        self.assertEqual(self.k.mods["vendor_hook_b"]["params"]["name"], "a;touch /tmp/pwned")

    def test_one_failure_does_not_stop_the_other_modules(self):
        hooks = {"mem_hooks": {"state": "unloaded"}, "vendor_hook_b": {"params": {"refill_cpus": "7"}}}
        rows = self.rows(vh.apply(SER, hooks))
        self.assertFalse(rows["mem_hooks.state"]["ok"])
        self.assertTrue(rows["vendor_hook_b.refill_cpus"]["ok"])

    def test_module_order_follows_the_config_order(self):
        self.k.mods["a_mod"] = dict(refcnt=0, deps=[], permanent=False, params={"p": "0"})
        order = [r["param"] for r in vh.apply(SER, {"vendor_hook_b": {}, "a_mod": {"params": {"p": 1}}})]
        self.assertEqual(order, ["vendor_hook_b.state", "a_mod.state", "a_mod.p"])

    def test_prints_one_line_per_result_in_the_sysctl_format(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            vh.apply(SER, {"vendor_hook_b": {"params": {"refill_cpus": "0-3"}}, "mem_hooks": {"state": "unloaded"}})
        out = buf.getvalue()
        self.assertRegex(out, r"vendor_hook_b\.refill_cpus\s+= '0-3'\s+\[OK\]")
        self.assertRegex(out, r"mem_hooks\.state\s+= 'loaded'\s+\[MISMATCH\(期望=unloaded\)\]")

    def test_summarize_shape_for_the_manifest(self):
        rows = vh.apply(SER, {"vendor_hook_b": {"params": {"refill_cpus": "0-3"}}})
        self.assertEqual(vh.summarize(rows), {"vendor_hook_b": {"state": "loaded", "params": {"refill_cpus": "0-3"}}})

    def test_unsafe_names_are_rejected_again_at_the_api_level(self):
        for bad in ({"a;id": {}}, {"m": {"params": {"p;id": 1}}}):
            with self.subTest(bad=bad), self.assertRaises(vh.VendorHookError):
                vh.apply(SER, bad)
        self.assertEqual(self.k.cmds, [], "名字不合法时一条命令都不能发出去")


# ======================================================================= 只读检查

class CheckTest(KernelCase):
    def test_check_never_changes_anything(self):
        before = json.dumps(self.k.mods, sort_keys=True)
        hooks = {"vendor_hook_b": {"params": {"refill_cpus": "0-3"}}, "mem_hooks": {"state": "unloaded"},
                 "vendor_hook_c": {"ko": "/vendor_dlkm/lib/modules/vendor_hook_c.ko", "params": {"mode": 1}}}
        vh.check(SER, hooks)
        self.assertEqual(json.dumps(self.k.mods, sort_keys=True), before)
        self.assertFalse(set(self.k.verbs()) & {"insmod", "rmmod", "echo"})

    def test_reports_match_and_diff_with_the_right_words(self):
        rows = self.rows(vh.check(SER, {"vendor_hook_b": {"params": {"refill_cpus": "(null)", "enable": 0}}}))
        self.assertTrue(rows["vendor_hook_b.state"]["ok"])
        self.assertTrue(rows["vendor_hook_b.refill_cpus"]["ok"])
        self.assertFalse(rows["vendor_hook_b.enable"]["ok"])                    # 现在是 Y，期望 0

    def test_tells_you_in_advance_that_a_module_cannot_be_unloaded(self):
        rows = self.rows(vh.check(SER, {"mem_hooks": {"state": "unloaded"}, "busy_mod": {"state": "unloaded"},
                                        "vendor_hook_b": {"state": "unloaded"}}))
        self.assertIn("卸不掉：[permanent]", rows["mem_hooks.state"]["note"])
        self.assertIn("引用计数 2", rows["busy_mod.state"]["note"])
        self.assertEqual(rows["vendor_hook_b.state"]["note"], "", "能卸的不该吓人")
        self.assertFalse(any(r["ok"] for r in rows.values()))

    def test_warns_when_it_cannot_load_later(self):
        r = vh.check(SER, {"vendor_hook_c": {}})[0]
        self.assertFalse(r["ok"])
        self.assertIn("没写 ko", r["note"])
        self.assertTrue(vh.check(SER, {"vendor_hook_c": {"ko": "/vendor_dlkm/lib/modules/vendor_hook_c.ko"}})[0]["note"] == "")

    def test_params_of_a_module_that_is_not_loaded(self):
        rows = vh.check(SER, {"vendor_hook_c": {"params": {"mode": 1}}})
        self.assertEqual(rows[1]["actual"], "(模块未加载)")
        rows = vh.check(SER, {"vendor_hook_b": {"params": {"nope": 1}}})
        self.assertEqual(rows[1]["actual"], "(没有这个参数)")


# ======================================================================= runner

class RunnerStageTest(KernelCase):
    def test_noop_when_not_configured(self):
        self.assertEqual(runner._apply_vendor_hooks(SER, {}), {})
        self.assertEqual(runner._apply_vendor_hooks(SER, {"vendor_hooks": {}}), {})
        self.assertEqual(self.k.cmds, [])

    def test_success_returns_manifest_fields(self):
        out = runner._apply_vendor_hooks(SER, {"vendor_hooks": {"vendor_hook_b": {"params": {"refill_cpus": "2"}}}})
        self.assertEqual(out, {"vendor_hooks": {"vendor_hook_b": {"state": "loaded", "params": {"refill_cpus": "2"}}}})

    def test_failure_stops_the_run_and_names_every_reason(self):
        with self.assertRaises(RuntimeError) as ctx:
            runner._apply_vendor_hooks(SER, {"vendor_hooks": {
                "mem_hooks": {"state": "unloaded"}, "vendor_hook_b": {"params": {"typo": 1}}}})
        msg = str(ctx.exception)
        self.assertIn("vendor_hooks verify failed", msg)
        self.assertIn("mem_hooks.state", msg)
        self.assertIn("[permanent]", msg)
        self.assertIn("vendor_hook_b.typo", msg)

    def test_runs_before_zram_and_sysctl_in_a_round(self):
        """每轮的执行顺序：vendor_hooks → zram → sysctl 自检。直接看 _run_one_round 里三个调用的先后。"""
        import inspect
        body = inspect.getsource(runner._run_one_round)
        order = [body.index(call) for call in ("_apply_vendor_hooks(", "_apply_zram(", "_apply_sysctl_verify(")]
        self.assertEqual(order, sorted(order), "顺序被打乱了")
        # 重启（precondition.restart）在它们之前，所以模块不会因为重启又回到开机状态
        self.assertLess(body.index("reboot_device_and_wait"), order[0])


# ======================================================================= modes

class ModesTest(KernelCase):
    def _write(self, hooks, **conf):
        import tempfile
        d = Path(tempfile.mkdtemp(prefix="expf_vh_"))
        self.addCleanup(__import__("shutil").rmtree, d, True)
        p = d / "c.json"
        cfg = _cfg(hooks, **conf)
        cfg["sample_config"] = {"enabled": False}          # 假内核只会 /proc/modules 和模块参数，不关采样器它会去读 /proc/vmstat
        p.write_text(json.dumps(cfg), encoding="utf-8")
        return str(p)

    def _run(self, fn, *args):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("exp_framework.transport.ensure_privilege"), \
                mock.patch("exp_framework.transport.setup"), \
                mock.patch("exp_framework.modes.running_runs", return_value=[]):
            rc = fn(*args)
        return rc, out.getvalue(), err.getvalue()

    def test_validate_describes_vendor_hooks(self):
        from exp_framework import modes
        cfg = _cfg({"vendor_hook_b": {"params": {"a": 1}}, "mem_hooks": {"state": "unloaded"}})
        text = "\n".join(modes.describe(cfg))
        self.assertIn("vendor_hooks: {vendor_hook_b=loaded+1参数, mem_hooks=unloaded}", text)

    def test_check_is_read_only_and_exits_nonzero_on_a_diff(self):
        from exp_framework import modes
        rc, out, _ = self._run(modes.run_check, self._write({"vendor_hook_b": {"params": {"refill_cpus": "0-3"}}}), SER)
        self.assertEqual(rc, 1)
        self.assertIn("[vendor_hooks] 1 个模块（只读", out)
        self.assertIn("DIFF(期望=0-3)", out)
        self.assertEqual(self.k.mods["vendor_hook_b"]["params"]["refill_cpus"], "(null)")

    def test_check_ok_exits_zero(self):
        from exp_framework import modes
        rc, out, _ = self._run(modes.run_check, self._write({"vendor_hook_b": {}}), SER)
        self.assertEqual(rc, 0, out)

    def test_apply_writes_then_reads_back_and_runs_before_zram_and_sysctl(self):
        from exp_framework import modes
        path = self._write({"vendor_hook_b": {"params": {"refill_cpus": "0-3"}}},
                           sysctl_nodes=[{"param": "x", "path": "/proc/sys/vm/swappiness", "expected": "60"}])
        rc, out, _ = self._run(modes.run_apply, path, SER, False)
        self.assertIn("vendor_hooks 1 个模块", out)
        self.assertLess(out.index("[vendor_hooks]"), out.index("[sysctl_nodes]"))
        self.assertEqual(self.k.mods["vendor_hook_b"]["params"]["refill_cpus"], "0-3")

    def test_apply_reports_the_unloadable_module_and_returns_1(self):
        from exp_framework import modes
        rc, out, _ = self._run(modes.run_apply, self._write({"mem_hooks": {"state": "unloaded"}}), SER, False)
        self.assertEqual(rc, 1)
        self.assertIn("[permanent]", out)

    def test_sample_mode_strips_vendor_hooks_so_it_never_changes_the_device(self):
        from exp_framework import modes
        new = modes.sample_config_for(_cfg({"mem_hooks": {"state": "unloaded"}}), SER, None)
        self.assertNotIn("vendor_hooks", new["config"])


# ======================================================================= UI

try:
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except Exception:                                                   # pragma: no cover
    HAVE_QT = False


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class UiRoundTripTest(unittest.TestCase):
    """配置界面还不认识 vendor_hooks 的专门编辑器，但它必须能载入、显示、原样导出，不丢不改。"""

    def test_template_with_vendor_hooks_loads_shows_and_exports_unchanged(self):
        import os
        import shutil
        import tempfile
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        QApplication.instance() or QApplication([])
        from test_ui_export import _make_window
        win = _make_window(self)
        hooks = {"vendor_hook_b": {"state": "loaded", "params": {"refill_cpus": "0-3"}, "description": "回收线程绑核"},
                 "vendor_hook_c": {"state": "unloaded"}}
        tpl = json.loads((ROOT / "config" / "default_memstress_manifest.json").read_text(encoding="utf-8"))
        tpl["config"]["vendor_hooks"] = hooks
        d = Path(tempfile.mkdtemp(prefix="expf_vhui_"))
        self.addCleanup(shutil.rmtree, d, True)
        (d / "vh.json").write_text(json.dumps(tpl), encoding="utf-8")
        win._load_template(str(d / "vh.json"))
        self.assertIsNotNone(win.model.find_path("config.vendor_hooks.vendor_hook_b.params.refill_cpus"))
        self.assertEqual(win.build_submit_config()["config"]["vendor_hooks"], hooks)


if __name__ == "__main__":
    unittest.main()
