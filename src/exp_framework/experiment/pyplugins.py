"""单文件 Python 插件：把一个 `.py` 文件（或一个含 `__init__.py` 的目录）丢进插件目录，
就多了一个平台 / 后端 / 采样器。

    <插件根>/platforms/myboard.py      里面 @register_platform("myboard") class ...
    <插件根>/platforms/myboard/        多文件时用包目录，里面 __init__.py 注册
    <插件根>/backends/mytest.py        里面 @register("mytest") class ...
    <插件根>/samplers/mysamp.py        里面 @register_sampler class ...
    <插件根>/transports/mylink.py      里面 @register_transport("mylink") class ...(Transport 子类)

插件根（和清单型包同一批）：仓库根 → $XDG_CONFIG_HOME/expf → $EXPF_PLUGIN_DIRS（冒号分隔，
其下同样分 platforms/ backends/ samplers/）。文件名/目录名以 `_` 或 `.` 开头的被忽略（放辅助模块用）。

信任等级：**加载 = 在 expf 进程里执行这个文件**（runner、调度器守护进程、GUI 都会加载），权限就是你自己的账号。
这和清单型包的 entry 脚本一个信任级别（也是你写的代码，也以你的身份跑），区别是它跑在框架进程里而不是子进程里——
文件有 bug（死循环、sys.exit）会影响加载它的那个进程，所以别把不信任的文件放进插件目录。

加载失败**不静默**：
  - 进程启动加载时往 stderr 打一行（哪个文件、什么原因）；
  - 配置里用到了加载失败的插件名，validate_config 报错时会附上这些原因；
  - `expf manifest check` 逐个列出所有插件文件的 OK/FAIL 与原因。
一个文件加载失败，整个文件都不生效（不会留下注册一半的状态），其它文件不受影响。

重名**报错**，且不覆盖：与内置、清单型包、其它插件文件同名的，整个文件被拒绝。
"""
from __future__ import annotations

import importlib.util
import sys
import traceback
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from exp_framework.experiment import manifest as mf

KINDS = ("platform", "backend", "sampler", "transport")
_SUB = {"platform": "platforms", "backend": "backends", "sampler": "samplers", "transport": "transports"}
_DECORATOR = {"platform": "@register_platform", "backend": "@register", "sampler": "@register_sampler",
              "transport": "@register_transport"}
_LABEL = {"platform": "平台", "backend": "后端", "sampler": "采样器", "transport": "传输"}

# kind -> {文件路径: [注册的名字]}（成功的） / {文件路径: 失败原因}（失败的）
WARN = True          # 加载失败时是否往 stderr 打一行（`expf manifest check` 自己会逐个列出，关掉避免重复）
LOADED: Dict[str, Dict[str, List[str]]] = {k: {} for k in KINDS}
LOAD_ERRORS: Dict[str, Dict[str, str]] = {k: {} for k in KINDS}


@dataclass
class Result:
    path: Path
    registered: List[Tuple[str, str]] = field(default_factory=list)    # [(kind, name)]
    error: Optional[str] = None


def _registries() -> Dict[str, dict]:
    from exp_framework.experiment.experiment import REGISTRY
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    from exp_framework.experiment.sampler import SAMPLER_REGISTRY
    from exp_framework.transport import TRANSPORT_REGISTRY
    return {"platform": PLATFORM_REGISTRY, "backend": REGISTRY, "sampler": SAMPLER_REGISTRY,
            "transport": TRANSPORT_REGISTRY}


def registry(kind: str) -> dict:
    """该种类的注册表（name → 类）。"""
    return _registries()[kind]


def plugin_roots(kind: str) -> List[Path]:
    return mf.default_roots(kind)


def files_in(root: Path) -> List[Path]:
    """一个插件根下的候选：`*.py` 文件，以及含 `__init__.py` 的包目录（多文件插件）。

    `_` / `.` 开头的文件和目录忽略（放辅助模块用）。不递归。
    """
    root = Path(root)
    if not root.is_dir():
        return []
    out: List[Path] = []
    for p in sorted(root.iterdir()):
        if p.name.startswith(("_", ".")):
            continue
        if p.is_file() and p.suffix == ".py":
            out.append(p)
        elif p.is_dir() and (p / "__init__.py").is_file():
            out.append(p)
    return out


def plugin_files(kind: str, roots: Optional[Sequence[Path]] = None) -> List[Path]:
    """插件根下的候选（单文件 `*.py` 或包目录），去重后按路径排序。"""
    out: List[Path] = []
    for root in (plugin_roots(kind) if roots is None else roots):
        out += files_in(root)
    return list(dict.fromkeys(out))


def _describe_exception(exc: BaseException, path: Path) -> str:
    where = ""
    if not isinstance(exc, SyntaxError):          # SyntaxError 的文字里已经带文件和行号
        for fr in reversed(traceback.extract_tb(exc.__traceback__)):
            if fr.filename == str(path):
                where = f"（{path.name}:{fr.lineno}）"
                break
    return f"{type(exc).__name__}: {exc}{where}"


def load_file(path: Path, expect: Optional[str] = None) -> Result:
    """加载一个插件（单文件 `.py` 或包目录）。`expect` = 它所在目录对应的种类（强制只注册这一种）；None = 不限（`manifest check` 用）。

    失败（异常 / 重名 / 没注册任何东西 / 种类不符）→ 回滚这个文件注册的一切，整个文件不生效。
    """
    path = Path(path).resolve()
    regs = _registries()
    before = {k: dict(r) for k, r in regs.items()}
    entry = path / "__init__.py" if path.is_dir() else path
    modname = f"expf_plugin_{path.stem}_{zlib.crc32(str(path).encode()):08x}"
    error: Optional[str] = None
    try:
        spec = importlib.util.spec_from_file_location(
            modname, entry,
            submodule_search_locations=[str(path)] if path.is_dir() else None)
        if spec is None or spec.loader is None:
            raise ImportError("无法作为 Python 模块加载")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[modname] = mod
        spec.loader.exec_module(mod)
    except (Exception, SystemExit) as exc:         # 插件的任何失败都要被记录，不能带崩加载它的进程
        error = _describe_exception(exc, entry)

    added: List[Tuple[str, str]] = []
    clashes: List[str] = []
    for kind, reg in regs.items():
        for name, cls in list(reg.items()):
            if name not in before[kind]:
                added.append((kind, name))
            elif before[kind][name] is not cls:    # 装饰器已经把同名的内置/包/其它插件覆盖了 → 还原
                reg[name] = before[kind][name]
                clashes.append(f"{_LABEL[kind]} {name!r}")

    if error is None and clashes:
        error = ("重名，不覆盖已有的: " + "、".join(clashes)
                 + "（与内置、清单型包或其它插件同名；改个名字再放进来）")
    if error is None and expect is not None:
        wrong = [(k, n) for k, n in added if k != expect]
        if wrong:
            k, n = wrong[0]
            error = (f"放在 {_SUB[expect]}/ 下却注册了{_LABEL[k]} {n!r}，请移到 {_SUB[k]}/")
        elif not added:
            error = f"没有注册任何{_LABEL[expect]}（文件里需要 {_DECORATOR[expect]} 装饰一个类）"
    if error is None and not added:
        error = "没有注册任何东西（需要 @register_platform / @register / @register_sampler 装饰一个类）"

    if error is not None:                          # 回滚：不留下注册一半的状态
        for kind, name in added:
            regs[kind].pop(name, None)
        sys.modules.pop(modname, None)
        return Result(path, [], error)
    return Result(path, added, None)


def _record(kind: str, res: Result) -> None:
    if res.error is not None:
        LOAD_ERRORS[kind][str(res.path)] = res.error
    else:
        LOADED[kind][str(res.path)] = [n for _, n in res.registered]


def unload(kind: str) -> None:
    """撤销本种类已加载插件的注册（幂等重载、测试清理用）。"""
    reg = _registries()[kind]
    for names in LOADED[kind].values():
        for n in names:
            reg.pop(n, None)
    LOADED[kind].clear()
    LOAD_ERRORS[kind].clear()


def load(kind: str, roots: Optional[Sequence[Path]] = None, warn: bool = True) -> None:
    """发现并加载该种类的全部插件文件（幂等：先撤销上一次加载的）。失败的往 stderr 打一行。"""
    unload(kind)
    for f in plugin_files(kind, roots):
        _record(kind, load_file(f, expect=kind))
    if warn and WARN:
        for path, msg in LOAD_ERRORS[kind].items():
            print(f"[expf] Python 插件加载失败 {path}\n       {msg}\n"
                  f"       （`expf manifest check` 可列出全部插件的状态）", file=sys.stderr)


def check(path: Path) -> Result:
    """`expf manifest check` 用：已经由标准目录加载过的直接给出当时的结果，否则现在加载一次（不限种类）。"""
    rp = str(Path(path).resolve())
    for kind in KINDS:
        if rp in LOADED[kind]:
            return Result(Path(rp), [(kind, n) for n in LOADED[kind][rp]], None)
        if rp in LOAD_ERRORS[kind]:
            return Result(Path(rp), [], LOAD_ERRORS[kind][rp])
    return load_file(Path(rp), expect=None)


def load_errors_note(kind: str) -> str:
    """附在“未知名字”报错后面：有插件文件加载失败时把原因带上（用户配置的名字多半就是它）。"""
    errs = LOAD_ERRORS.get(kind) or {}
    if not errs:
        return ""
    lines = "\n".join(f"    - {p}: {m}" for p, m in errs.items())
    return f"\n  另有 {len(errs)} 个 Python {_LABEL[kind]}插件加载失败（名字多半就在其中）:\n{lines}"
