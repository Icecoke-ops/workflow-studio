"""模块边界测试：用 AST 扫 import，守住单仓里的逻辑拆分。

规则（与各模块 AGENTS.md 一致）：

- iceengine/ 模块级只 import 标准库和 iceengine.*；pandas / numpy 这类可选依赖
  只能在函数内惰性 import；任何时候都不许 import studio / wfplatform / plugins / hooks。
- studio/ 不许 import wfplatform / plugins / hooks；用引擎只能走 iceengine.public。
- wfplatform/ 不许 import studio / plugins / hooks；用引擎只能走 iceengine.public。
- plugins/<名字>/ 不许跨插件 import，也不许 import studio / wfplatform / hooks；
  用引擎只能走 iceengine.public。
- hooks/<名字>/ 不许跨钩子 import，也不许 import studio / wfplatform / plugins；
  用引擎只能走 iceengine.public。

tests/ 自己不受限：白盒测试允许 import 内部模块。
"""

import ast
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import check, run_cases  # noqa: E402

FIRST_PARTY = {"iceengine", "studio", "wfplatform", "plugins", "hooks"}
ENGINE_ENTRY = {"iceengine", "iceengine.public"}
SKIP_DIRS = {"__pycache__", ".git", "node_modules"}


def _py_files(base, skip=()):
    base = Path(base)
    return sorted(
        path
        for path in base.rglob("*.py")
        if not (set(path.parts) & SKIP_DIRS) and not (set(path.parts) & set(skip))
    )


def _imports(path):
    """产出 (行号, 模块名, 是否模块级 import)；相对 import 不参与边界判断。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module_level = {id(node) for node in tree.body}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, id(node) in module_level
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            yield node.lineno, node.module or "", id(node) in module_level


def _top(module):
    return module.split(".", 1)[0]


def _scan(paths, *, forbidden, engine_entry=None, engine_without_third_party=False):
    """返回违规描述列表；空列表表示边界干净。"""
    problems = []
    for path in paths:
        rel = path.relative_to(ROOT).as_posix()
        for lineno, module, at_module_level in _imports(path):
            top = _top(module)
            where = f"{rel}:{lineno} import {module!r}"
            if top in forbidden:
                problems.append(f"{where}：不允许 import {top}")
            if engine_entry is not None and top == "iceengine" and module not in engine_entry:
                problems.append(
                    f"{where}：引擎能力只能从 iceengine.public 取，不能 import 内部模块"
                )
            if (
                engine_without_third_party
                and at_module_level
                and top not in sys.stdlib_module_names
                and top != "iceengine"
            ):
                problems.append(
                    f"{where}：引擎模块级只能用标准库，第三方依赖请在函数内惰性 import"
                )
    return problems


def case_iceengine_boundary():
    paths = sorted((ROOT / "iceengine").glob("*.py"))
    check(bool(paths), "iceengine/ 下没有找到 .py 文件")
    problems = _scan(
        paths,
        forbidden={"studio", "wfplatform", "plugins", "hooks"},
        engine_without_third_party=True,
    )
    check(not problems, "iceengine 边界被破坏：\n" + "\n".join(problems))


def case_studio_boundary():
    paths = _py_files(ROOT / "studio", skip={"web", "landing"})
    problems = _scan(
        paths,
        forbidden={"wfplatform", "plugins", "hooks"},
        engine_entry=ENGINE_ENTRY,
    )
    check(not problems, "studio 边界被破坏：\n" + "\n".join(problems))


def case_platform_boundary():
    paths = _py_files(ROOT / "wfplatform", skip={"data", "workspace"})
    problems = _scan(
        paths,
        forbidden={"studio", "plugins", "hooks"},
        engine_entry=ENGINE_ENTRY,
    )
    check(not problems, "wfplatform 边界被破坏：\n" + "\n".join(problems))


def _plugin_names():
    base = ROOT / "plugins"
    return sorted(
        path.name
        for path in base.iterdir()
        if path.is_dir() and (path / "components.py").is_file()
    )


def case_plugins_boundary():
    names = _plugin_names()
    check(bool(names), "plugins/ 下没有找到任何插件目录")
    problems = []
    for name in names:
        paths = _py_files(ROOT / "plugins" / name)
        problems.extend(
            _scan(
                paths,
                forbidden={"studio", "wfplatform", "hooks"} | (set(names) - {name}),
                engine_entry=ENGINE_ENTRY,
            )
        )
    check(not problems, "插件边界被破坏：\n" + "\n".join(problems))


def _hook_names():
    base = ROOT / "hooks"
    return sorted(path.name for path in base.iterdir() if path.is_dir())


def case_hooks_boundary():
    names = _hook_names()
    check(bool(names), "hooks/ 下没有找到任何钩子目录")
    problems = []
    for name in names:
        paths = _py_files(ROOT / "hooks" / name)
        problems.extend(
            _scan(
                paths,
                forbidden={"studio", "wfplatform", "plugins"} | (set(names) - {name}),
                engine_entry=ENGINE_ENTRY,
            )
        )
    check(not problems, "钩子边界被破坏：\n" + "\n".join(problems))


def case_public_api_resolves():
    from iceengine import public

    check(bool(public.__all__), "iceengine.public 必须声明 __all__")
    check(
        len(public.__all__) == len(set(public.__all__)),
        f"iceengine.public.__all__ 有重复项：{public.__all__}",
    )
    missing = [name for name in public.__all__ if not hasattr(public, name)]
    check(not missing, f"iceengine.public.__all__ 里这些名字没有实际导出：{missing}")


def case_packaging_metadata():
    path = ROOT / "pyproject.toml"
    check(path.is_file(), "缺少 pyproject.toml，引擎无法作为独立包分发")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    project = data.get("project", {})
    check(project.get("name") == "iceengine", f"发行名不对：{project.get('name')!r}")
    check(project.get("dependencies") == [], "引擎必须是零依赖发行包")
    packages = data.get("tool", {}).get("setuptools", {}).get("packages", [])
    check(packages == ["iceengine"], f"wheel 只应包含 iceengine，实际 {packages!r}")
    scripts = project.get("scripts", {})
    check(
        scripts.get("iceengine") == "iceengine.cli:main",
        f"缺少 iceengine 命令行入口：{scripts!r}",
    )
    check(
        project.get("dynamic") == ["version"],
        "版本号应动态读取 iceengine.__version__，不要在 pyproject 里再抄一份",
    )


CASES = [
    ("iceengine 不依赖后端，且模块级零第三方依赖", case_iceengine_boundary),
    ("studio 不碰 wfplatform/plugins/hooks，只用 iceengine.public", case_studio_boundary),
    ("wfplatform 不碰 studio/plugins/hooks，只用 iceengine.public", case_platform_boundary),
    ("插件之间零跨包 import，只用 iceengine.public", case_plugins_boundary),
    ("钩子之间零跨包 import，只用 iceengine.public", case_hooks_boundary),
    ("iceengine.public 导出的名字都存在", case_public_api_resolves),
    ("pyproject 只打包 iceengine 且零依赖", case_packaging_metadata),
]


def main():
    return run_cases("boundaries", CASES)


if __name__ == "__main__":
    sys.exit(main())
