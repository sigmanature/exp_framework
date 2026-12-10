"""共享偏好：~/.config/expf/preferences.json —— expf CLI、expf UI、log_view 读同一份。

一个 schema（SCHEMA）同时驱动：取值校验、`expf config` 的帮助与报错、UI 偏好对话框的说明与占位符。

分层（后者覆盖前者），`expf config list/get` 会告诉你每个值来自哪一层：
    默认  <  用户文件  <  环境变量  <  命令行 `expf -c KEY=VALUE ...`
环境变量名写在 schema 的 `env` 里（如 editor.command ← EXPF_EDITOR）。

编辑器命令是**模板**，不经 shell：`shlex.split` 成参数列表后，每个参数里的 `{file}` `{line}` `{dir}` 被原样替换
（路径里有空格、引号、`;`、`$()` 都只是普通字符）。模板里没写 `{file}` 就把路径追加在最后。
editor.command 没设置（所有层都没有）时的回退链：`$VISUAL` → `$EDITOR` → 内置默认 `code`。

本模块只依赖标准库和 experiment.manifest（取值词汇），不碰 Qt，log_view 可以直接 import。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from exp_framework.experiment import manifest as mf

BUILTIN_EDITOR = "code"
PLACEHOLDERS = ("file", "line", "dir")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
# 从图形界面/网页（没有终端）启动会卡住或立刻退出的编辑器
TERMINAL_EDITORS = frozenset({"vi", "vim", "nvim", "nano", "pico", "micro", "joe", "ed", "less", "more"})

SCHEMA_RAW: Dict[str, Dict[str, Any]] = {
    "editor.command": {
        "type": "string", "default": "", "env": "EXPF_EDITOR",
        "description": ("用编辑器打开一个文件的命令模板，不经 shell。占位符 {file}（文件）{line}（行号，缺省 1）{dir}（所在目录）；"
                        "没写 {file} 就把路径追加在最后。例: code --goto {file}:{line}。"
                        "不设置时回退 $VISUAL → $EDITOR → code"),
    },
    "editor.dir_command": {
        "type": "string", "default": "", "env": "EXPF_EDITOR_DIR",
        "description": ("用编辑器打开一个目录的命令模板（占位符同上；没写 {dir} 就把目录追加在最后）。"
                        "不设置时取 editor.command 的程序名 + {dir}（如 code --goto {file}:{line} → code {dir}）"),
    },
}
_ENV_BY_KEY = {k: v.pop("env") for k, v in SCHEMA_RAW.items()}
SCHEMA: Dict[str, Dict[str, Any]] = mf.normalize_params(SCHEMA_RAW, "preferences")

ORIGIN_LABEL = {"default": "默认", "user": "用户文件", "env": "环境变量", "cli": "命令行 -c"}
# 值来源：越靠后优先级越高
LAYERS = ("default", "user", "env", "cli")


class PreferencesError(ValueError):
    """偏好文件/取值不合法（消息里带文件、键、原因，便于定位）。"""


@dataclass(frozen=True)
class Value:
    key: str
    value: Any
    origin: str                 # default | user | env | cli
    source: str                 # 默认→""；用户文件→文件路径；环境变量→变量名；命令行→"-c"

    def where(self) -> str:
        """给人看的来源（带路径/变量名）。"""
        if self.origin == "user":
            return f"{ORIGIN_LABEL['user']} {self.source}"
        if self.origin == "env":
            return f"{ORIGIN_LABEL['env']} {self.source}"
        return ORIGIN_LABEL[self.origin]


# ------------------------------------------------------------------ 取值与文件

def user_file() -> Path:
    """用户偏好文件。环境变量 EXPF_PREFERENCES 可改单个文件位置（测试/多套环境用）。"""
    override = os.environ.get("EXPF_PREFERENCES")
    if override:
        return Path(override)
    from exp_framework.utils import xdg
    return xdg.config_home() / "preferences.json"


def coerce(key: str, text: str) -> Any:
    """把命令行/环境变量里的字符串按 schema 的类型转成值；转不了抛 PreferencesError。"""
    spec = _spec(key)
    t = spec["type"]
    if t == "string":
        return text
    if t == "boolean":
        low = text.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise PreferencesError(f"{key}: 应为 boolean（true/false），得到 {text!r}")
    if t == "integer":
        try:
            return int(text.strip())
        except ValueError:
            raise PreferencesError(f"{key}: 应为 integer，得到 {text!r}") from None
    raise PreferencesError(f"{key}: 不支持从字符串转换 {t} 类型")


def _spec(key: str) -> Dict[str, Any]:
    if key not in SCHEMA:
        import difflib
        hint = difflib.get_close_matches(key, list(SCHEMA), n=1)
        sugg = f"（是不是 {hint[0]!r}？）" if hint else ""
        raise PreferencesError(f"未知偏好 {key!r}{sugg}；已有: {sorted(SCHEMA)}")
    return SCHEMA[key]


def check_value(key: str, value: Any) -> None:
    """按 schema 校验一个值（类型/枚举 + 键自己的规则，如命令模板能不能解析）。不合法抛 PreferencesError。"""
    _spec(key)
    errs = mf.check_values(SCHEMA, {key: value}, "preferences")
    if errs:
        raise PreferencesError("; ".join(errs))
    if key in ("editor.command", "editor.dir_command") and value:
        problem = template_problem(value)
        if problem:
            raise PreferencesError(f"{key}: {problem}")


def load_user() -> Dict[str, Any]:
    """读用户文件（不存在 = 空）。文件坏了/有未知键/类型不对一律抛 PreferencesError——不静默回退到默认值。"""
    path = user_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PreferencesError(f"{path}: 读不出来: {exc}") from None
    if not isinstance(data, dict):
        raise PreferencesError(f"{path}: 顶层应为对象，得到 {type(data).__name__}")
    errs: List[str] = []
    for key, val in data.items():
        try:
            check_value(key, val)
        except PreferencesError as exc:
            errs.append(str(exc))
    if errs:
        raise PreferencesError(f"{path} 有不合法的内容:\n  - " + "\n  - ".join(errs)
                               + "\n  （用 `expf config set/unset` 修，或直接编辑该文件）")
    return data


_CLI_OVERRIDES: Dict[str, Any] = {}


def set_cli_overrides(items: Optional[Sequence[str]]) -> Dict[str, Any]:
    """安装本进程的命令行层（`expf -c KEY=VALUE`，可重复）。传 None/空 = 清除。返回解析后的字典。"""
    _CLI_OVERRIDES.clear()
    for item in items or ():
        key, sep, text = item.partition("=")
        if not sep:
            raise PreferencesError(f"-c 需要 KEY=VALUE，得到 {item!r}")
        key = key.strip()
        value = coerce(key, text)
        check_value(key, value)
        _CLI_OVERRIDES[key] = value
    return dict(_CLI_OVERRIDES)


def resolve(env: Optional[Mapping[str, str]] = None, user: Optional[Mapping[str, Any]] = None) -> Dict[str, Value]:
    """合并四层，返回每个键的 Value（含来源）。`user` = 用这份内容代替用户文件（UI 保存前预览用）。"""
    env = os.environ if env is None else env
    user = load_user() if user is None else user
    path = str(user_file())
    out: Dict[str, Value] = {}
    for key, spec in SCHEMA.items():
        v = Value(key, spec.get("default"), "default", "")
        if key in user:
            v = Value(key, user[key], "user", path)
        var = _ENV_BY_KEY.get(key)
        if var and var in env and env[var] != "":
            val = coerce(key, env[var])
            check_value(key, val)
            v = Value(key, val, "env", var)
        if key in _CLI_OVERRIDES:
            v = Value(key, _CLI_OVERRIDES[key], "cli", "-c")
        out[key] = v
    return out


def get(key: str) -> Value:
    _spec(key)
    return resolve()[key]


def _write_user(data: Mapping[str, Any]) -> Path:
    path = user_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(dict(sorted(data.items())), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def set_user(key: str, text_or_value: Any) -> Tuple[Any, Any, Path]:
    """写用户文件（先校验，原子写）。返回 (旧值, 新值, 文件路径)。字符串按 schema 类型转换。"""
    spec = _spec(key)
    value = text_or_value
    if isinstance(value, str) and spec["type"] != "string":      # 命令行传来的都是字符串
        value = coerce(key, value)
    check_value(key, value)
    data = load_user()
    old = data.get(key, SCHEMA[key].get("default"))
    data[key] = value
    return old, value, _write_user(data)


def unset_user(key: str) -> Tuple[Any, Path]:
    """从用户文件删除一个键（回到更低层的值）。返回 (旧值或 None, 文件路径)。"""
    _spec(key)
    data = load_user()
    old = data.pop(key, None)
    if old is None and not user_file().exists():
        return None, user_file()                  # 本来就没有文件，不为了“删除”去创建一个
    return old, _write_user(data)


# ------------------------------------------------------------------ 编辑器命令模板

def template_problem(template: str) -> Optional[str]:
    """模板不合法时返回原因，合法返回 None。"""
    try:
        parts = shlex.split(template)
    except ValueError as exc:
        return f"命令模板解析失败（引号不配对？）: {exc}"
    if not parts:
        return "命令模板是空的"
    unknown = sorted({m for p in parts for m in _PLACEHOLDER_RE.findall(p)} - set(PLACEHOLDERS))
    if unknown:
        return f"未知占位符 {{{unknown[0]}}}；可用: " + " ".join("{%s}" % p for p in PLACEHOLDERS)
    if _PLACEHOLDER_RE.search(parts[0]):
        return "程序名（第一个词）里不能有占位符"
    return None


def expand(template: str, *, file: Optional[str] = None, line: Optional[int] = None,
           dir: Optional[str] = None, append: str = "file") -> List[str]:
    """模板 → 参数列表（不经 shell）。模板里 {file} 和 {dir} 一个都没写时，把路径追加成最后一个参数：
    `append` = "file" 追加文件，"dir" 追加目录。"""
    problem = template_problem(template)
    if problem:
        raise PreferencesError(problem)
    values = {"file": file, "line": str(line if line else 1), "dir": dir}
    parts = shlex.split(template)
    used = {m for p in parts for m in _PLACEHOLDER_RE.findall(p)}
    out: List[str] = []
    for p in parts:
        def sub(m: "re.Match[str]") -> str:
            name = m.group(1)
            if values[name] is None:
                raise PreferencesError(f"模板用了 {{{name}}}，但这次没有对应的值")
            return str(values[name])
        out.append(_PLACEHOLDER_RE.sub(sub, p))
    if not (used & {"file", "dir"}):
        out.append(str(values["file" if append == "file" else "dir"]))
    return out


@dataclass(frozen=True)
class EditorCommand:
    template: str
    origin: str                  # 给人看的来源说明


def effective_editor(prefs: Optional[Mapping[str, Value]] = None,
                     env: Optional[Mapping[str, str]] = None) -> EditorCommand:
    """打开文件的命令：偏好（任一层）→ $VISUAL → $EDITOR → 内置默认。"""
    prefs = resolve(env) if prefs is None else prefs
    env = os.environ if env is None else env
    v = prefs["editor.command"]
    if v.value:
        return EditorCommand(v.value, f"editor.command（{v.where()}）")
    for var in ("VISUAL", "EDITOR"):
        if env.get(var):
            return EditorCommand(env[var], f"环境变量 ${var}（editor.command 没有设置）")
    return EditorCommand(BUILTIN_EDITOR, "内置默认（editor.command 没有设置，也没有 $VISUAL/$EDITOR）")


def effective_dir_editor(prefs: Optional[Mapping[str, Value]] = None,
                         env: Optional[Mapping[str, str]] = None) -> EditorCommand:
    """打开目录的命令：editor.dir_command → 否则取打开文件命令的程序名 + {dir}。"""
    prefs = resolve(env) if prefs is None else prefs
    v = prefs["editor.dir_command"]
    if v.value:
        return EditorCommand(v.value, f"editor.dir_command（{v.where()}）")
    base = effective_editor(prefs, env)
    program = shlex.split(base.template)[0]
    return EditorCommand(f"{shlex.quote(program)} {{dir}}", f"由打开文件的命令推出（{base.origin}）")


OPEN_TEST_LINE = 3


def open_test_target(directory: bool = False) -> Tuple[Path, int]:
    """“测试打开”用的示例文件（directory=True 返回它所在的目录）和行号。

    固定放在用户私有的缓存目录（$XDG_CACHE_HOME 或 ~/.cache 下的 expf/open_test/），每次覆盖重写——
    不在共享的 /tmp 里每按一次建一个新目录（那样会越攒越多，且 /tmp 上的固定路径可被别的用户抢占）。"""
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    folder = base / "expf" / "open_test"
    folder.mkdir(parents=True, exist_ok=True)
    sample = folder / "expf_open_test.txt"
    sample.write_text("expf 编辑器测试打开\n如果你在编辑器里看到这个文件，说明命令可用。\n第 3 行，光标应该落在这里。\n",
                      encoding="utf-8")
    return (folder if directory else sample), OPEN_TEST_LINE


@dataclass
class OpenResult:
    ok: bool
    argv: List[str]
    origin: str
    message: str
    returncode: Optional[int] = None      # None = 还在运行（或没等）

    def describe(self) -> str:
        return f"{'OK' if self.ok else '失败'}: {self.message}\n  命令: {shlex.join(self.argv)}\n  来源: {self.origin}"


def open_target(path: str, line: Optional[int] = None, *, wait_s: float = 0.0, interactive: bool = False,
                prefs: Optional[Mapping[str, Value]] = None, popen=subprocess.Popen) -> OpenResult:
    """用编辑器打开文件（带行号）或目录；不经 shell，后台启动，不阻塞调用者。

    wait_s > 0：等这么久看命令是否立刻失败（测试打开用）——退出码非 0 就把它的 stderr 末尾带回来。
    interactive=True：调用者有终端（CLI 里），终端编辑器（vim…）也允许，前台运行直到退出。
    """
    p = Path(path)
    is_dir = p.is_dir()
    ec = effective_dir_editor(prefs) if is_dir else effective_editor(prefs)
    try:
        argv = expand(ec.template, file=str(p), line=line, dir=str(p if is_dir else p.parent),
                      append="dir" if is_dir else "file")
    except PreferencesError as exc:
        return OpenResult(False, [], ec.origin, f"命令模板不能用: {exc}")
    program = argv[0]
    if shutil.which(program) is None:
        return OpenResult(False, argv, ec.origin,
                          f"找不到可执行文件 {program!r}。设置你的编辑器: expf config set editor.command '<命令模板>'")
    if not interactive and os.path.basename(program) in TERMINAL_EDITORS:
        return OpenResult(False, argv, ec.origin,
                          f"{os.path.basename(program)} 是终端编辑器，从图形界面/网页打不开。"
                          f"设置一个图形编辑器: expf config set editor.command '<命令模板>'（例: code --goto {{file}}:{{line}}）")
    if interactive:
        try:
            rc = subprocess.call(argv)
        except OSError as exc:
            return OpenResult(False, argv, ec.origin, f"启动失败: {exc}")
        return OpenResult(rc == 0, argv, ec.origin, f"编辑器已退出，返回码 {rc}", rc)
    with tempfile.TemporaryFile() as errlog:
        try:
            proc = popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=errlog if wait_s > 0 else subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            return OpenResult(False, argv, ec.origin, f"启动失败: {exc}")
        if wait_s <= 0:
            return OpenResult(True, argv, ec.origin, f"已启动（pid {proc.pid}）")
        try:
            rc = proc.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            return OpenResult(True, argv, ec.origin, f"已启动，{wait_s:g} 秒后仍在运行（pid {proc.pid}）")
        errlog.seek(0)
        tail = errlog.read().decode("utf-8", "replace").strip().splitlines()[-5:]
    if rc == 0:
        return OpenResult(True, argv, ec.origin, "命令已返回 0（编辑器通常已接手打开）", 0)
    return OpenResult(False, argv, ec.origin,
                      f"命令立刻失败，返回码 {rc}" + (f"：{' | '.join(tail)}" if tail else ""), rc)
