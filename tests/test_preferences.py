"""共享偏好 ~/.config/expf/preferences.json：分层 + 来源、schema 校验、编辑器命令模板（不经 shell）、expf config 子命令。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework import cli  # noqa: E402
from exp_framework.utils import preferences as P  # noqa: E402

ENV_KEYS = ("EXPF_PREFERENCES", "EXPF_EDITOR", "EXPF_EDITOR_DIR", "VISUAL", "EDITOR", "XDG_CACHE_HOME")


class PrefCase(unittest.TestCase):
    """每个用例：隔离的偏好文件、干净的环境变量、干净的命令行层。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_pref_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["EXPF_PREFERENCES"] = str(self.tmp / "preferences.json")
        os.environ["XDG_CACHE_HOME"] = str(self.tmp / "cache")          # 测试打开的示例文件落在这里，不碰真实的 ~/.cache
        P.set_cli_overrides(None)
        self.addCleanup(self._restore)

    def _restore(self):
        P.set_cli_overrides(None)
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    @property
    def pref_file(self) -> Path:
        return self.tmp / "preferences.json"

    def fake_editor(self, body="exit 0", name="fake_editor") -> Path:
        """一个记录自己收到的参数（每行一个）的“编辑器”，真的被 subprocess 启动。"""
        script = self.tmp / name
        log = self.tmp / (name + ".args")
        script.write_text(f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a" >> "{log}"; done\n{body}\n', encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    def recorded_args(self, name="fake_editor"):
        log = self.tmp / (name + ".args")
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()


class LayeringTest(PrefCase):
    def test_default_when_nothing_is_set(self):
        v = P.get("editor.command")
        self.assertEqual((v.value, v.origin), ("", "default"))

    def test_layers_override_in_order_with_origin_tracked(self):
        self.pref_file.write_text(json.dumps({"editor.command": "from-user"}))
        v = P.get("editor.command")
        self.assertEqual((v.value, v.origin, v.source), ("from-user", "user", str(self.pref_file)))
        os.environ["EXPF_EDITOR"] = "from-env"
        v = P.get("editor.command")
        self.assertEqual((v.value, v.origin, v.source), ("from-env", "env", "EXPF_EDITOR"))
        P.set_cli_overrides(["editor.command=from-cli"])
        v = P.get("editor.command")
        self.assertEqual((v.value, v.origin), ("from-cli", "cli"))
        P.set_cli_overrides(None)
        os.environ.pop("EXPF_EDITOR")
        self.assertEqual(P.get("editor.command").origin, "user")

    def test_empty_env_var_does_not_count_as_set(self):
        self.pref_file.write_text(json.dumps({"editor.command": "from-user"}))
        os.environ["EXPF_EDITOR"] = ""
        self.assertEqual(P.get("editor.command").origin, "user")

    def test_other_keys_are_independent(self):
        os.environ["EXPF_EDITOR"] = "e"
        self.assertEqual(P.get("editor.dir_command").origin, "default")

    def test_cli_override_is_per_process_and_replaceable(self):
        P.set_cli_overrides(["editor.command=a"])
        P.set_cli_overrides(["editor.dir_command=b"])
        self.assertEqual(P.get("editor.command").origin, "default", "后一次安装替换前一次，不累加")
        self.assertEqual(P.get("editor.dir_command").value, "b")


class ValidationTest(PrefCase):
    def test_unknown_key_suggests_the_close_one(self):
        with self.assertRaisesRegex(P.PreferencesError, r"是不是 'editor\.command'"):
            P.set_user("editr.command", "x")

    def test_bad_template_is_rejected_with_the_reason(self):
        for text, needle in (("code {nope}", "未知占位符 {nope}"), ("'unclosed", "引号不配对"),
                             ("   ", "空的"), ("{file} --x", "程序名")):
            with self.subTest(text=text), self.assertRaisesRegex(P.PreferencesError, needle):
                P.set_user("editor.command", text)
        self.assertFalse(self.pref_file.exists(), "校验失败不写盘")

    def test_wrong_type_in_the_file_is_an_error_not_a_silent_default(self):
        self.pref_file.write_text(json.dumps({"editor.command": 5}))
        with self.assertRaisesRegex(P.PreferencesError, "应为 string"):
            P.load_user()

    def test_unknown_key_and_broken_json_in_the_file_are_errors(self):
        self.pref_file.write_text(json.dumps({"editr.command": "x"}))
        with self.assertRaisesRegex(P.PreferencesError, "未知偏好 'editr.command'"):
            P.resolve()
        self.pref_file.write_text("{not json")
        with self.assertRaisesRegex(P.PreferencesError, "读不出来"):
            P.resolve()
        self.pref_file.write_text("[1]")
        with self.assertRaisesRegex(P.PreferencesError, "顶层应为对象"):
            P.resolve()

    def test_bad_env_and_cli_values_are_errors(self):
        os.environ["EXPF_EDITOR"] = "code {nope}"
        with self.assertRaisesRegex(P.PreferencesError, "未知占位符"):
            P.resolve()
        os.environ.pop("EXPF_EDITOR")
        with self.assertRaises(P.PreferencesError):
            P.set_cli_overrides(["editor.command=code {nope}"])
        with self.assertRaisesRegex(P.PreferencesError, "KEY=VALUE"):
            P.set_cli_overrides(["editor.command"])

    def test_set_and_unset_roundtrip_with_atomic_write(self):
        old, new, path = P.set_user("editor.command", "code --goto {file}:{line}")
        self.assertEqual((old, new, path), ("", "code --goto {file}:{line}", self.pref_file))
        self.assertEqual(sorted(os.listdir(self.tmp)), ["preferences.json"], "不留 .tmp")
        self.assertEqual(json.loads(self.pref_file.read_text()), {"editor.command": "code --goto {file}:{line}"})
        old, path = P.unset_user("editor.command")
        self.assertEqual(old, "code --goto {file}:{line}")
        self.assertEqual(json.loads(self.pref_file.read_text()), {})
        self.assertEqual(P.get("editor.command").origin, "default")

    def test_unset_does_not_create_a_file_that_was_never_there(self):
        old, _ = P.unset_user("editor.command")
        self.assertIsNone(old)
        self.assertFalse(self.pref_file.exists())

    def test_schema_uses_the_shared_param_vocabulary(self):
        for key, spec in P.SCHEMA.items():
            self.assertEqual(spec["type"], "string", key)
            self.assertTrue(spec["description"], f"{key} 缺说明（CLI/UI 的提示都靠它）")
        self.assertEqual(set(P._ENV_BY_KEY), set(P.SCHEMA), "每个键都声明了环境变量名")


class TemplateTest(PrefCase):
    def test_placeholders_are_substituted_verbatim_without_a_shell(self):
        evil = "/tmp/a b/c;touch pwned $(id) `id` 'q\".py"
        argv = P.expand("code --goto {file}:{line}", file=evil, line=7)
        self.assertEqual(argv, ["code", "--goto", f"{evil}:7"], "路径里的特殊字符只是普通字符")

    def test_line_defaults_to_one_and_dir_works(self):
        self.assertEqual(P.expand("ed {file} +{line} {dir}", file="/a/b", dir="/a"), ["ed", "/a/b", "+1", "/a"])

    def test_path_is_appended_when_the_template_has_no_path_placeholder(self):
        self.assertEqual(P.expand("vim -p", file="/x/y"), ["vim", "-p", "/x/y"])
        self.assertEqual(P.expand("code -n", dir="/d", append="dir"), ["code", "-n", "/d"])

    def test_not_appended_when_the_template_already_mentions_the_path(self):
        self.assertEqual(P.expand("meld {dir}", file="/a/b", dir="/a"), ["meld", "/a"])

    def test_quoted_arguments_stay_one_argument(self):
        self.assertEqual(P.expand("sh -c 'echo {file}'", file="/p"), ["sh", "-c", "echo /p"])

    def test_dir_command_defaults_to_the_program_of_the_file_command(self):
        P.set_user("editor.command", "code --goto {file}:{line}")
        self.assertEqual(P.effective_dir_editor().template, "code {dir}")
        P.set_user("editor.dir_command", "code -n {dir}")
        self.assertEqual(P.effective_dir_editor().template, "code -n {dir}")


class FallbackChainTest(PrefCase):
    def test_chain_is_preference_then_visual_then_editor_then_builtin(self):
        ec = P.effective_editor()
        self.assertEqual(ec.template, "code")
        self.assertIn("内置默认", ec.origin)
        os.environ["EDITOR"] = "nano-ish"
        self.assertEqual((P.effective_editor().template, "$EDITOR" in P.effective_editor().origin), ("nano-ish", True))
        os.environ["VISUAL"] = "visual-ed"
        self.assertEqual(P.effective_editor().template, "visual-ed", "VISUAL 先于 EDITOR")
        P.set_user("editor.command", "mine {file}")
        self.assertEqual(P.effective_editor().template, "mine {file}", "偏好先于 VISUAL")
        self.assertIn("用户文件", P.effective_editor().origin)

    def test_expf_editor_env_beats_the_user_file_and_visual(self):
        P.set_user("editor.command", "from-file")
        os.environ["VISUAL"] = "visual-ed"
        os.environ["EXPF_EDITOR"] = "from-env"
        self.assertEqual(P.effective_editor().template, "from-env")


class OpenTargetTest(PrefCase):
    def setUp(self):
        super().setUp()
        self.target = self.tmp / "my file; touch pwned.txt"
        self.target.write_text("x")

    def test_really_launches_the_configured_command_with_expanded_arguments(self):
        ed = self.fake_editor()
        P.set_user("editor.command", f"{ed} --goto {{file}}:{{line}}")
        res = P.open_target(str(self.target), 12, wait_s=3.0)
        self.assertTrue(res.ok, res.describe())
        self.assertEqual(self.recorded_args(), ["--goto", f"{self.target}:12"])
        self.assertFalse((self.tmp / "pwned.txt").exists(), "没有经 shell")

    def test_directory_target_uses_the_dir_command(self):
        ed = self.fake_editor()
        P.set_user("editor.command", f"{ed} --file {{file}}")
        P.set_user("editor.dir_command", f"{ed} --dir {{dir}}")
        res = P.open_target(str(self.tmp), wait_s=3.0)
        self.assertTrue(res.ok, res.describe())
        self.assertEqual(self.recorded_args(), ["--dir", str(self.tmp)])

    def test_directory_without_dir_command_uses_the_program_plus_dir(self):
        ed = self.fake_editor()
        P.set_user("editor.command", f"{ed} --goto {{file}}:{{line}}")
        res = P.open_target(str(self.tmp), wait_s=3.0)
        self.assertTrue(res.ok, res.describe())
        self.assertEqual(self.recorded_args(), [str(self.tmp)])

    def test_failure_reports_exit_code_and_stderr_tail(self):
        ed = self.fake_editor('echo "bad flag --nope" >&2\nexit 3')
        P.set_user("editor.command", f"{ed} {{file}}")
        res = P.open_target(str(self.target), wait_s=3.0)
        self.assertFalse(res.ok)
        self.assertEqual(res.returncode, 3)
        self.assertIn("返回码 3", res.message)
        self.assertIn("bad flag --nope", res.message)
        self.assertIn("命令:", res.describe())
        self.assertIn("来源: editor.command（用户文件", res.describe())

    def test_still_running_after_the_wait_counts_as_started(self):
        ed = self.fake_editor("sleep 5")
        P.set_user("editor.command", f"{ed} {{file}}")
        res = P.open_target(str(self.target), wait_s=0.3)
        self.assertTrue(res.ok)
        self.assertIsNone(res.returncode)
        self.assertIn("仍在运行", res.message)

    def test_fire_and_forget_returns_immediately(self):
        ed = self.fake_editor("sleep 5")
        P.set_user("editor.command", f"{ed} {{file}}")
        res = P.open_target(str(self.target))
        self.assertTrue(res.ok)
        self.assertIn("已启动（pid", res.message)

    def test_missing_program_says_what_to_do(self):
        P.set_user("editor.command", "no-such-editor-xyz {file}")
        res = P.open_target(str(self.target))
        self.assertFalse(res.ok)
        self.assertIn("找不到可执行文件 'no-such-editor-xyz'", res.message)
        self.assertIn("expf config set editor.command", res.message)

    def test_terminal_editors_are_refused_from_non_interactive_contexts(self):
        os.environ["EDITOR"] = "vim"
        res = P.open_target(str(self.target))
        self.assertFalse(res.ok)
        self.assertIn("终端编辑器", res.message)
        self.assertIn("code --goto {file}:{line}", res.message)

    def test_interactive_context_may_use_a_terminal_editor_style_command(self):
        ed = self.fake_editor()
        P.set_user("editor.command", f"{ed} {{file}}")
        res = P.open_target(str(self.target), interactive=True)
        self.assertTrue(res.ok, res.describe())
        self.assertEqual(self.recorded_args(), [str(self.target)])


class OpenTestTargetTest(PrefCase):
    """“测试打开”的示例文件：固定在用户私有缓存目录里反复覆盖，不在 /tmp 里每按一次建一个新目录。"""

    def test_same_location_every_time_and_nothing_accumulates(self):
        first, line = P.open_test_target()
        second, _ = P.open_test_target()
        self.assertEqual((first, line), (second, 3))
        self.assertEqual(first, self.tmp / "cache" / "expf" / "open_test" / "expf_open_test.txt")
        self.assertEqual(sorted(os.listdir(first.parent)), ["expf_open_test.txt"])
        self.assertTrue(first.read_text(encoding="utf-8").splitlines()[2].startswith("第 3 行"), "光标应落的第 3 行确实存在")

    def test_directory_variant_and_overwrite_of_a_damaged_sample(self):
        sample, _ = P.open_test_target()
        sample.write_text("被改坏了", encoding="utf-8")
        folder, _ = P.open_test_target(directory=True)
        self.assertEqual(folder, sample.parent)
        self.assertIn("测试打开", sample.read_text(encoding="utf-8"), "每次都重写，不依赖上次留下的内容")

    def test_falls_back_to_home_cache_without_xdg(self):
        os.environ.pop("XDG_CACHE_HOME")
        os.environ["HOME"] = str(self.tmp / "home")
        try:
            path, _ = P.open_test_target()
        finally:
            os.environ.pop("HOME")
        self.assertEqual(path, self.tmp / "home" / ".cache" / "expf" / "open_test" / "expf_open_test.txt")


class ConfigCliTest(PrefCase):
    def test_list_shows_values_origin_and_the_effective_commands(self):
        rc, out, _ = self.cli("config", "list", "--show-origin")
        self.assertEqual(rc, 0)
        self.assertIn("editor.command", out)
        self.assertIn("[默认]", out)
        self.assertIn("实际用来打开文件的命令: code", out)
        self.assertIn("还不存在", out)
        os.environ["VISUAL"] = "vis"
        _, out, _ = self.cli("config", "list")
        self.assertIn("实际用来打开文件的命令: vis    ← 环境变量 $VISUAL", out)
        self.assertNotIn("[默认]", out, "没有 --show-origin 就不逐项标来源")

    def test_list_json(self):
        P.set_user("editor.command", "mine")
        rc, out, _ = self.cli("config", "list", "--json")
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["values"]["editor.command"], {"value": "mine", "origin": "user", "source": str(self.pref_file)})
        self.assertEqual(data["effective"]["editor"]["command"], "mine")

    def test_set_get_unset(self):
        rc, out, _ = self.cli("config", "set", "editor.command", "code --goto {file}:{line}")
        self.assertEqual(rc, 0)
        self.assertIn("(未设置) → code --goto {file}:{line}", out)
        self.assertIn(str(self.pref_file), out)
        rc, out, _ = self.cli("config", "get", "editor.command")
        self.assertEqual((rc, out.strip()), (0, "code --goto {file}:{line}"))
        rc, out, _ = self.cli("config", "get", "editor.command", "--show-origin")
        self.assertIn("\t[用户文件 ", out)
        rc, out, _ = self.cli("config", "unset", "editor.command")
        self.assertEqual(rc, 0)
        self.assertIn("已从", out)
        rc, out, _ = self.cli("config", "unset", "editor.command")
        self.assertIn("本来就没有", out)

    def test_set_warns_when_a_higher_layer_still_wins(self):
        os.environ["EXPF_EDITOR"] = "from-env"
        rc, out, _ = self.cli("config", "set", "editor.command", "mine")
        self.assertEqual(rc, 0)
        self.assertIn("注意: 环境变量 EXPF_EDITOR 仍然覆盖这个值", out)

    def test_errors_return_2_and_explain(self):
        for argv, needle in ((("config", "set", "editr.command", "x"), "是不是 'editor.command'"),
                              (("config", "set", "editor.command", "code {nope}"), "未知占位符"),
                              (("config", "get", "nope"), "未知偏好")):
            with self.subTest(argv=argv):
                rc, _, err = self.cli(*argv)
                self.assertEqual(rc, 2)
                self.assertIn(needle, err)

    def test_dash_c_overrides_for_this_invocation_only(self):
        P.set_user("editor.command", "from-file")
        rc, out, _ = self.cli("-c", "editor.command=from-cli", "config", "get", "editor.command", "--show-origin")
        self.assertEqual(rc, 0)
        self.assertIn("from-cli\t[命令行 -c]", out)
        rc, out, _ = self.cli("config", "get", "editor.command")
        self.assertEqual(out.strip(), "from-file", "下一次调用不受影响")

    def test_dash_c_bad_value_fails_fast(self):
        rc, _, err = self.cli("-c", "editor.command=code {nope}", "config", "list")
        self.assertEqual(rc, 2)
        self.assertIn("未知占位符", err)

    def test_broken_preferences_file_is_reported_not_ignored(self):
        self.pref_file.write_text("{oops")
        rc, _, err = self.cli("config", "list")
        self.assertEqual(rc, 2)
        self.assertIn("读不出来", err)

    def test_test_open_runs_the_real_command_and_reports_it(self):
        ed = self.fake_editor()
        P.set_user("editor.command", f"{ed} --goto {{file}}:{{line}}")
        rc, out, _ = self.cli("config", "test-open")
        self.assertEqual(rc, 0, out)
        self.assertIn("OK:", out)
        self.assertIn("命令:", out)
        args = self.recorded_args()
        self.assertEqual(args[0], "--goto")
        self.assertEqual(args[1], f"{self.tmp / 'cache' / 'expf' / 'open_test' / 'expf_open_test.txt'}:3")

    def test_test_open_target_with_line_suffix(self):
        ed = self.fake_editor()
        P.set_user("editor.command", f"{ed} --goto {{file}}:{{line}}")
        f = self.tmp / "real.txt"
        f.write_text("x")
        rc, out, _ = self.cli("config", "test-open", f"{f}:42")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.recorded_args(), ["--goto", f"{f}:42"])

    def test_test_open_failure_returns_1(self):
        ed = self.fake_editor("exit 9")
        P.set_user("editor.command", f"{ed} {{file}}")
        rc, out, _ = self.cli("config", "test-open")
        self.assertEqual(rc, 1)
        self.assertIn("失败", out)

    def test_test_open_dry_run_starts_nothing_and_creates_nothing(self):
        ed = self.fake_editor()
        P.set_user("editor.command", f"{ed} {{file}}")
        rc, out, _ = self.cli("config", "test-open", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("只演练", out)
        self.assertEqual(self.recorded_args(), [])
        self.assertFalse((self.tmp / "cache").exists(), "演练不写任何文件")

    def test_test_open_missing_target(self):
        rc, _, err = self.cli("config", "test-open", str(self.tmp / "nope.txt"))
        self.assertEqual(rc, 2)
        self.assertIn("不存在", err)


if __name__ == "__main__":
    unittest.main()
