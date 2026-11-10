"""生命周期 hook：名字匹配、when 过滤、payload/环境变量、失败不阻塞。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.experiment import hooks as hookmod  # noqa: E402
from exp_framework.experiment.validation import (  # noqa: E402
    ConfigError, validate_config)


def _cfg(run_dir, event, command, **entry):
    return {event: [{"command": command, **entry}]}


class HookRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_hooks_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()

    def test_exact_and_glob_both_fire(self):
        out = self.run_dir / "calls.txt"
        cfg = {
            "run.finish.after": [{"command": f"echo exact >> {out}"}],
            "*.after": [{"command": f"echo glob >> {out}"}],
            "run.before": [{"command": f"echo never >> {out}"}],
        }
        h = hookmod.HookRunner(cfg, exp_id="E", run_dir=self.run_dir)
        h.fire("run.finish.after", {"status": "finished"})
        lines = out.read_text().splitlines()
        self.assertEqual(lines, ["exact", "glob"])

    def test_when_filter(self):
        out = self.run_dir / "calls.txt"
        cfg = {"run.execute.after": [
            {"command": f"echo bad >> {out}", "when": {"valid": False}},
            {"command": f"echo ok >> {out}", "when": {"valid": True}},
        ]}
        h = hookmod.HookRunner(cfg, exp_id="E", run_dir=self.run_dir)
        h.fire("run.execute.after", {"valid": True})
        self.assertEqual(out.read_text().splitlines(), ["ok"])
        self.assertEqual(h.errors, [])

    def test_payload_on_stdin_and_env(self):
        script = self.run_dir / "dump.sh"
        script.write_text(
            "#!/bin/sh\n"
            "cat > payload.json\n"
            "printf '%s|%s|%s|%s' \"$EXPF_HOOK\" \"$EXPF_EXP_ID\" "
            "\"$EXPF_SERIAL\" \"$(pwd)\" > env.txt\n", encoding="utf-8")
        script.chmod(0o755)
        h = hookmod.HookRunner(
            {"backend_round.execute.after": [{"command": str(script)}]},
            exp_id="E1", run_dir=self.run_dir, serial="S")
        h.fire("backend_round.execute.after",
               {"round": 2, "of": 3, "valid": False})
        data = json.loads((self.run_dir / "payload.json").read_text())
        self.assertEqual(data["hook"], "backend_round.execute.after")
        self.assertEqual(data["exp_id"], "E1")
        self.assertEqual(data["round"], 2)
        self.assertEqual(data["valid"], False)
        self.assertEqual((self.run_dir / "env.txt").read_text(),
                         f"backend_round.execute.after|E1|S|{self.run_dir}")

    def test_nonzero_exit_is_recorded_not_raised(self):
        h = hookmod.HookRunner(
            {"run.finish.after": [{"command": "exit 7"}]},
            exp_id="E", run_dir=self.run_dir)
        errs = h.fire("run.finish.after", {})
        self.assertEqual(len(errs), 1)
        self.assertIn("exit 7", errs[0]["error"])
        self.assertEqual(h.errors, errs)

    def test_timeout_is_recorded(self):
        h = hookmod.HookRunner(
            {"run.finish.after": [{"command": "sleep 2", "timeout_s": 0.2}]},
            exp_id="E", run_dir=self.run_dir)
        errs = h.fire("run.finish.after", {})
        self.assertEqual(errs[0]["error"], "timeout")

    def test_events_jsonl_is_appended_even_without_hooks(self):
        h = hookmod.HookRunner({}, exp_id="E", run_dir=self.run_dir)
        h.fire("round.execute.after", {"round": 1, "of": 3})
        lines = (self.run_dir / "events.jsonl").read_text().splitlines()
        payload = json.loads(lines[0])
        self.assertEqual(payload["hook"], "round.execute.after")
        self.assertEqual(payload["exp_id"], "E")
        self.assertEqual(payload["round"], 1)


class HookValidationTest(unittest.TestCase):
    def _cfg(self, hooks):
        return {"config_version": 2,
                "config": {"exp_ctx": {"exp_name": "t", "platform": "linux"},
                           "backend": {"name": "idle", "config": {}},
                           "hooks": hooks},
                "sample_config": {}}

    def test_accepts_exact_and_glob(self):
        validate_config(self._cfg({
            "run.finish.after": [{"command": "true"}],
            "*.after": [{"command": "true", "timeout_s": 5}],
        }))

    def test_rejects_unknown_event(self):
        with self.assertRaisesRegex(ConfigError, "匹配不到任何生命周期点"):
            validate_config(self._cfg({"run.nope.after": [{"command": "true"}]}))

    def test_rejects_bad_entry(self):
        with self.assertRaisesRegex(ConfigError, "command 必须是非空字符串"):
            validate_config(self._cfg({"run.finish.after": [{"timeout_s": 5}]}))
        with self.assertRaisesRegex(ConfigError, "未知字段"):
            validate_config(self._cfg({"run.finish.after": [
                {"command": "true", "blocking": True}]}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
