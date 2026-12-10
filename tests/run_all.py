"""逐个运行 tests/test_*.py 并汇总。

直接运行：python tests/run_all.py
按模块跑：python tests/run_all.py --only iceengine|studio|platform（可重复）
全部通过 exit 0，有失败 exit 1。
"""

import argparse
import importlib.util
import sys
import traceback
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent

ORDER = [
    "test_boundaries.py",
    "test_typeid.py",
    "test_schema.py",
    "test_env.py",
    "test_loader.py",
    "test_workflow.py",
    "test_runner.py",
    "test_dataio.py",
    "test_table.py",
    "test_dataset.py",
    "test_feature.py",
    "test_ml.py",
    "test_eval.py",
    "test_search.py",
    "test_cli.py",
    "test_preview.py",
    "test_serialize.py",
    "test_hooks.py",
    "test_run_log.py",
    "test_standalone.py",
    "test_contract.py",
    "test_frontend.py",
    "test_studio_api.py",
    "test_launcher.py",
    "test_platform_routes.py",
    "test_platform_runs.py",
    "test_platform_runstate.py",
    "test_platform_shapes.py",
]

# --only 的模块分组；边界测试是公共门禁，任何分组都跑。
GROUPS = {
    "iceengine": {
        "test_typeid.py",
        "test_schema.py",
        "test_env.py",
        "test_loader.py",
        "test_workflow.py",
        "test_runner.py",
        "test_dataio.py",
        "test_table.py",
        "test_dataset.py",
        "test_feature.py",
        "test_ml.py",
        "test_eval.py",
        "test_search.py",
        "test_cli.py",
        "test_preview.py",
        "test_serialize.py",
        "test_hooks.py",
        "test_run_log.py",
        "test_standalone.py",
    },
    "studio": {
        "test_contract.py",
        "test_frontend.py",
        "test_studio_api.py",
        "test_launcher.py",
    },
    "platform": {
        "test_platform_routes.py",
        "test_platform_runs.py",
        "test_platform_runstate.py",
        "test_platform_shapes.py",
    },
}
ALWAYS = {"test_boundaries.py"}


def load_test_module(path, index):
    spec = importlib.util.spec_from_file_location(f"_test_{index}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def collect_files():
    files = [TESTS_DIR / name for name in ORDER if (TESTS_DIR / name).is_file()]
    extra = sorted(
        path for path in TESTS_DIR.glob("test_*.py") if path.name not in ORDER
    )
    return files + extra


def _select(files, only):
    """按 --only 过滤；未归组的新测试始终运行，避免悄悄漏测。"""
    if not only:
        return files
    mapped = set(ALWAYS)
    for group in GROUPS.values():
        mapped |= group
    selected = set(ALWAYS)
    for group in only:
        selected |= GROUPS[group]
    unmapped = [path.name for path in files if path.name not in mapped]
    if unmapped:
        print(f"[提示] 这些测试还没归组，--only 下仍会运行：{unmapped}")
    return [
        path
        for path in files
        if path.name in selected or path.name in unmapped
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description="运行测试套件")
    parser.add_argument(
        "--only",
        action="append",
        choices=sorted(GROUPS),
        help="只跑某个模块的测试；可重复，例如 --only iceengine --only studio",
    )
    args = parser.parse_args(argv)

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    if str(TESTS_DIR) not in sys.path:
        sys.path.insert(0, str(TESTS_DIR))

    files = _select(collect_files(), args.only or [])
    if not files:
        print("没有找到任何 test_*.py")
        return 1

    failed = []
    for index, path in enumerate(files):
        print(f"\n===== {path.name} =====")
        try:
            module = load_test_module(path, index)
            code = module.main()
        except SystemExit as exc:
            code = exc.code or 0
        except Exception:
            traceback.print_exc()
            code = 1
        if code:
            failed.append(path.name)

    print("\n===== 汇总 =====")
    for path in files:
        print(f"{'FAIL' if path.name in failed else 'PASS'}  {path.name}")
    print(f"\n共 {len(files)} 个测试文件，失败 {len(failed)} 个")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
