"""iceengine.cli 命令行退出码与输出测试（同进程调用，不拉子进程）。

直接运行：python tests/test_cli.py
"""

import io
import json
import os
import re
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from iceengine.cli import _force_utf8, main as cli_main
from iceengine import cli as cli_mod

from _harness import (
    DEMO_WORKFLOW,
    RUN_ID_RE,
    check,
    env_guard,
    get_registry,
    plugin_source,
    run_cases,
    write_demo_data,
    write_plugin,
)

PLUGINS = str(ROOT / "plugins")
DEMO = str(DEMO_WORKFLOW)


def call_cli(argv):
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli_main(argv)
        except SystemExit as exc:  # argparse 的 rc2 走 SystemExit
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class _RecordingStream:
    """记录 reconfigure 调用的假输出流。"""

    def __init__(self):
        self.calls = []

    def reconfigure(self, **kwargs):
        self.calls.append(kwargs)


def case_force_utf8_reconfigure():
    stream = _RecordingStream()
    _force_utf8(stream)
    check(
        stream.calls == [{"encoding": "utf-8", "errors": "replace"}],
        f"_force_utf8 应调用 reconfigure(encoding='utf-8', errors='replace')，"
        f"实际 {stream.calls}",
    )


def case_force_utf8_without_reconfigure():
    stream = io.StringIO()
    check(not hasattr(stream, "reconfigure"), "StringIO 不应该有 reconfigure 属性")
    _force_utf8(stream)  # 不抛异常即通过


def case_validate_ok():
    code, out, err = call_cli(["-p", PLUGINS, "validate", DEMO])
    check(code == 0, f"validate 好文件应 exit 0，实际 {code}；stderr：{err!r}")
    check("[校验通过]" in out, f"缺少 [校验通过]：{out!r}")
    check("n1" in out, f"输出里应包含节点 id：{out!r}")
    check("n7" in out, f"输出里应包含末尾节点 id：{out!r}")
    check(err == "", f"好文件不应输出错误：{err!r}")


def case_validate_bad():
    raw = {"name": "bad", "nodes": [{"id": "n1", "plugin": "nope", "component": "X"}]}
    with tempfile.TemporaryDirectory(prefix="engine_cli_test_") as tmp:
        bad = Path(tmp) / "bad.json"
        bad.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        code, out, err = call_cli(["-p", PLUGINS, "validate", str(bad)])
    check(code == 1, f"validate 坏文件应 exit 1，实际 {code}")
    check("[错误]" in err, f"stderr 缺少 [错误]：{err!r}")
    check("[校验失败]" in err, f"stderr 缺少 [校验失败]：{err!r}")


def case_run_ok():
    # CLI 把 workspace 设成进程工作目录；demo 从那里读 data.csv、写 regression_out.csv。
    # 切到临时目录跑，先放好输入文件，别在工程根目录留东西。
    with tempfile.TemporaryDirectory(prefix="engine_cli_test_") as tmp:
        write_demo_data(tmp)
        previous = os.getcwd()
        os.chdir(tmp)
        try:
            code, out, err = call_cli(["-p", PLUGINS, "run", DEMO])
        finally:
            os.chdir(previous)
        check(
            (Path(tmp) / "regression_out.csv").is_file(),
            "SaveCSV 应把结果写到进程工作目录（${workspace}）下",
        )
    check(code == 0, f"run 好文件应 exit 0，实际 {code}；stderr：{err!r}")
    check("[开始执行]" in out, f"缺少 [开始执行]：{out!r}")
    check("[完成]" in out, f"缺少 [完成]：{out!r}")
    for node_id in ("n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8"):
        check(node_id in out, f"运行输出里应包含节点 {node_id}：{out!r}")
    check(err == "", f"run 好文件不应输出错误：{err!r}")


def case_run_bad():
    raw = {"name": "bad", "nodes": [{"id": "n1", "plugin": "nope", "component": "X"}]}
    with tempfile.TemporaryDirectory(prefix="engine_cli_test_") as tmp:
        bad = Path(tmp) / "bad.json"
        bad.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        code, out, err = call_cli(["-p", PLUGINS, "run", str(bad)])
    check(code == 1, f"run 坏文件应 exit 1，实际 {code}")
    check("[校验失败]" in err, f"stderr 缺少 [校验失败]：{err!r}")


def case_missing_file():
    code, out, err = call_cli(
        ["-p", PLUGINS, "validate", str(DEMO_WORKFLOW.parent / "nope.json")]
    )
    check(code == 1, f"不存在的文件应 exit 1，实际 {code}")
    check("[读取失败]" in err, f"stderr 缺少 [读取失败]：{err!r}")


def case_invalid_json_file():
    with tempfile.TemporaryDirectory(prefix="engine_cli_test_") as tmp:
        bad = Path(tmp) / "broken.json"
        bad.write_text("{not json", encoding="utf-8")
        code, out, err = call_cli(["-p", PLUGINS, "validate", str(bad)])
    check(code == 1, f"坏 JSON 应 exit 1，实际 {code}")
    check("[读取失败]" in err, f"stderr 缺少 [读取失败]：{err!r}")


def case_missing_plugins_dir():
    code, out, err = call_cli(["-p", str(ROOT / "no_such_plugins_dir"), "validate", DEMO])
    check(code == 0, f"插件目录不存在应 exit 0，实际 {code}")
    check("插件目录不存在" in err, f"stderr 应含目录警告：{err!r}")
    check("[校验通过]" in out, f"默认目录仍应生效：{out!r}")


def case_plugins_dir_before_after():
    with tempfile.TemporaryDirectory(prefix="engine_cli_test_") as tmp:
        root = Path(tmp)
        dir_a = root / "a"
        dir_b = root / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        write_plugin(
            dir_a, "clia", {"__init__.py": "", "components.py": plugin_source("clia")}
        )
        write_plugin(
            dir_b, "clib", {"__init__.py": "", "components.py": plugin_source("clib")}
        )
        before = call_cli(["-p", str(dir_a), "-p", str(dir_b), "plugins"])
        after = call_cli(["plugins", "-p", str(dir_a), "-p", str(dir_b)])
    check(
        before[0] == 0,
        f"-p 写在子命令前应 exit 0，实际 {before[0]}；stderr：{before[2]!r}",
    )
    check(
        after[0] == 0,
        f"-p 写在子命令后应 exit 0，实际 {after[0]}；stderr：{after[2]!r}",
    )
    check(before[1] == after[1], "两种写法的输出应一致")
    check(
        "clia" in before[1] and "clib" in before[1],
        f"两个目录的插件都应加载：{before[1]!r}",
    )


def case_plugins_dir_mixed():
    """-p 在子命令前后混写时，两边指定的目录都要参与扫描。"""
    with tempfile.TemporaryDirectory(prefix="engine_cli_test_") as tmp:
        root = Path(tmp)
        dir_a = root / "a"
        dir_b = root / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        write_plugin(
            dir_a,
            "climixa",
            {"__init__.py": "", "components.py": plugin_source("climixa")},
        )
        write_plugin(
            dir_b,
            "climixb",
            {"__init__.py": "", "components.py": plugin_source("climixb")},
        )
        code, out, err = call_cli(["-p", str(dir_a), "plugins", "-p", str(dir_b)])
    check(code == 0, f"-p 混写应 exit 0，实际 {code}；stderr：{err!r}")
    check(
        "climixa" in out and "climixb" in out,
        f"子命令前后的目录都应扫描到：{out!r}",
    )


def _env_probe_source():
    """__init__ 在 run 时执行，此时 env 已按启动值 → 工作流 → 命令行的顺序写好；
    把值打印出来，就能从 CLI 输出里读回最终生效的那一层。"""
    return plugin_source(
        "envprobe",
        class_name="EnvProbe",
        extra="import json\nimport os",
        attrs='    KEYS = ("workspace", "engine_version", "run_id", "workflow", "A", "B")',
        output_schema='{"value": {"type": "std_1.0@string"}}',
        invoke_body='return {"value": "done"}',
        init_body=(
            'print("ENVDUMP " + json.dumps('
            "{key: os.environ.get(key) for key in self.KEYS}))"
        ),
    )


def _write_env_probe(tmp):
    write_plugin(
        tmp,
        "envprobe",
        {"__init__.py": "", "components.py": _env_probe_source()},
    )


def _env_probe_workflow(tmp, name, extra=None):
    raw = {
        "name": name,
        "nodes": [
            {
                "id": "n1",
                "plugin": "envprobe",
                "component": "EnvProbe",
                "config": {},
                "inputs": {},
            }
        ],
    }
    if extra:
        raw.update(extra)
    path = Path(tmp) / f"{name}.json"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return path


def _read_env_dump(out):
    for line in out.splitlines():
        if line.startswith("ENVDUMP "):
            return json.loads(line[len("ENVDUMP ") :])
    raise AssertionError(f"run 输出里没有 ENVDUMP：{out!r}")


def case_env_option_before_after():
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_cli_env_") as tmp:
        _write_env_probe(tmp)
        wf = _env_probe_workflow(tmp, "envopts")
        before = call_cli(["-e", "A=1", "-e", "B=2", "-p", tmp, "run", str(wf)])
        after = call_cli(["-p", tmp, "run", str(wf), "-e", "A=1", "-e", "B=2"])
    check(
        before[0] == 0,
        f"-e 写在子命令前应 exit 0，实际 {before[0]}；stderr：{before[2]!r}",
    )
    check(
        after[0] == 0,
        f"-e 写在子命令后应 exit 0，实际 {after[0]}；stderr：{after[2]!r}",
    )
    before_env = _read_env_dump(before[1])
    after_env = _read_env_dump(after[1])
    for where, dump in (("前", before_env), ("后", after_env)):
        check(
            (dump.get("A"), dump.get("B")) == ("1", "2"),
            f"-e 写在子命令{where}没有生效：A={dump.get('A')!r} B={dump.get('B')!r}",
        )
    check(
        before_env.get("A") == after_env.get("A")
        and before_env.get("B") == after_env.get("B"),
        "两种写法解析出的环境变量应一致",
    )


def case_env_option_mixed_order():
    """-e 写在子命令前后混着来也要合并；同名时按出现顺序后者覆盖。"""
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_cli_env_") as tmp:
        _write_env_probe(tmp)
        wf = _env_probe_workflow(tmp, "envmix")
        mixed = call_cli(["-e", "A=1", "-p", tmp, "run", str(wf), "-e", "B=2"])
        ordered = call_cli(["-e", "A=1", "-p", tmp, "run", str(wf), "-e", "A=2"])
        mixed_env = _read_env_dump(mixed[1])
        ordered_env = _read_env_dump(ordered[1])
    check(mixed[0] == 0, f"混写 -e 应 exit 0，实际 {mixed[0]}；stderr：{mixed[2]!r}")
    check(
        (mixed_env.get("A"), mixed_env.get("B")) == ("1", "2"),
        f"-e 混写没合并全：A={mixed_env.get('A')!r} B={mixed_env.get('B')!r}",
    )
    check(
        ordered_env.get("A") == "2",
        f"同名 -e 应按出现顺序后者覆盖，实际 {ordered_env.get('A')!r}",
    )


def case_env_option_after_all_subcommands():
    """-e 写在 plugins / validate / run 三个子命令后面都要被接受，不能变成 exit 2。"""
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_cli_env_") as tmp:
        write_demo_data(tmp)
        previous = os.getcwd()
        os.chdir(tmp)
        try:
            plugins = call_cli(["-p", PLUGINS, "plugins", "-e", "A=1"])
            validated = call_cli(["-p", PLUGINS, "validate", "-e", "A=1", DEMO])
            executed = call_cli(["-p", PLUGINS, "run", "-e", "A=1", DEMO])
        finally:
            os.chdir(previous)
    for name, (code, out, err) in (
        ("plugins", plugins),
        ("validate", validated),
        ("run", executed),
    ):
        check(
            code == 0,
            f"{name} 子命令后写 -e 应 exit 0，实际 {code}；stderr：{err!r}",
        )
    check("dataio" in plugins[1], f"plugins 输出不对：{plugins[1]!r}")
    check("[校验通过]" in validated[1], f"validate 输出不对：{validated[1]!r}")
    check("[完成]" in executed[1], f"run 输出不对：{executed[1]!r}")


def case_env_option_invalid():
    code, out, err = call_cli(["-e", "A", "-p", PLUGINS, "validate", DEMO])
    check(code == 1, f"-e 缺 = 应 exit 1，实际 {code}")
    check("[环境变量错误]" in err, f"stderr 缺少 [环境变量错误]：{err!r}")
    check("'A'" in err, f"错误信息应指出非法项：{err!r}")
    with tempfile.TemporaryDirectory(prefix="engine_cli_env_") as tmp:
        out_path = Path(tmp) / "invalid_env.json"
        code_json, out_json, err_json = call_cli(
            ["-e", "A", "-p", PLUGINS, "validate", DEMO,
             "--json-out", str(out_path)]
        )
    check(
        code_json == 1,
        f"-e 缺 = 且带 --json-out 应 exit 1（行为统一），实际 {code_json}",
    )
    check(
        "[环境变量错误]" in err_json,
        f"stderr 缺少 [环境变量错误]：{err_json!r}",
    )


def case_env_priority():
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_cli_env_") as tmp:
        _write_env_probe(tmp)
        wf = _env_probe_workflow(
            tmp,
            "envpriority",
            extra={"env": {"workspace": "WORKFLOW_LEVEL", "engine_version": "WORKFLOW_LEVEL"}},
        )
        code, out, err = call_cli(
            ["-p", tmp, "-e", "workspace=CLI_LEVEL", "run", str(wf)]
        )
        dump = _read_env_dump(out)
    check(code == 0, f"run 应 exit 0，实际 {code}；stderr：{err!r}")
    for key in ("workspace", "engine_version", "run_id"):
        check(dump.get(key) is not None, f"组件初始化时 {key} 应存在：{dump!r}")
    check(
        dump.get("workspace") == "CLI_LEVEL",
        f"命令行应覆盖工作流 env，实际 {dump.get('workspace')!r}",
    )
    check(
        dump.get("engine_version") == "WORKFLOW_LEVEL",
        f"工作流 env 应覆盖启动值，实际 {dump.get('engine_version')!r}",
    )
    check(
        dump.get("workflow") == str(wf.resolve()),
        f"workflow 应是传入 JSON 的绝对路径，实际 {dump.get('workflow')!r}",
    )
    check(
        RUN_ID_RE.match(dump.get("run_id") or ""),
        f"run_id 格式应为 YYYYmmdd-HHMMSS-xxxx，实际 {dump.get('run_id')!r}",
    )


def case_plugins_command():
    code, out, err = call_cli(["-p", PLUGINS, "plugins"])
    check(code == 0, f"plugins 子命令应 exit 0，实际 {code}；stderr：{err!r}")
    for token in (
        "dataio",
        "dataset",
        "eval",
        "feature",
        "ml",
        "search",
        "table",
        "LoadCSV",
        "PredictModel",
        "GeneticSearch",
        "SplitXY",
        "EvaluateRegression",
    ):
        check(token in out, f"输出里应包含 {token}：{out!r}")
    check("类型" in out, f"输出里应包含类型清单：{out!r}")
    check("组件" in out, f"输出里应包含组件清单：{out!r}")
    # 不断言 desc 的措辞（一句话会随文案改）：从加载器取真实 desc，验证 CLI 原样打印；
    # 端口名是结构契约，可以稳定断言。
    fill = get_registry().get_component("table", "FillMissing")
    check(fill.desc != "", "FillMissing 应声明 desc，否则这条断言没有意义")
    check(fill.desc in out, f"输出里应原样打印 FillMissing 的 desc：{fill.desc!r}")
    check("入 reference" in out, f"FillMissing 的输入端口 reference 应出现在输出：{out!r}")
    check(err == "", f"plugins 子命令不应输出错误：{err!r}")


def _demo_order():
    return ["n1", "n4", "n2", "n3", "n8", "n5", "n6", "n7"]


def _read_json_file(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _run_with_json_out(tmp, flow, out_path):
    previous = os.getcwd()
    os.chdir(tmp)
    try:
        return call_cli(["-p", PLUGINS, "run", str(flow), "--json-out", str(out_path)])
    finally:
        os.chdir(previous)


def _write_broken_demo(tmp):
    raw = json.loads(Path(DEMO).read_text(encoding="utf-8"))
    # n2 的特征列改成不存在的列：能通过校验，执行期在 SplitXY 报「列不存在」。
    raw["nodes"][1]["config"]["feature"] = ["nope"]
    path = Path(tmp) / "fail_run.flow"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return path


def case_json_out_run_ok():
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_cli_json_") as tmp:
        write_demo_data(tmp)
        out_path = Path(tmp) / "run_result.json"
        code, out, err = _run_with_json_out(tmp, DEMO, out_path)
        check(code == 0, f"run --json-out 应 exit 0，实际 {code}；stderr：{err!r}")
        check(out_path.is_file(), f"结果文件应写出：{out_path}")
        payload = _read_json_file(out_path)
        check(
            set(payload) == {"ok", "errors", "warnings", "order", "nodes"},
            f"结果文件应恰好五字段：{sorted(payload)}",
        )
        check(payload["ok"] is True and payload["errors"] == [], f"结果文件 ok：{payload}")
        check(payload["order"] == _demo_order(), f"order 应为拓扑序：{payload['order']}")
        check(
            [node["id"] for node in payload["nodes"]] == _demo_order(),
            f"nodes 顺序应与 order 一致：{[node['id'] for node in payload['nodes']]}",
        )
        check(
            all(
                isinstance(node["ms"], (int, float))
                and not isinstance(node["ms"], bool)
                and round(node["ms"], 2) == node["ms"]
                for node in payload["nodes"]
            ),
            f"ms 应是两位小数：{[node['ms'] for node in payload['nodes']]}",
        )
        check("[开始执行]" in out and "[完成]" in out, f"stdout 仍是人读文本：{out!r}")
        check(not out.lstrip().startswith("{"), f"stdout 不应变成 JSON：{out!r}")


def case_json_out_validate_ok():
    with tempfile.TemporaryDirectory(prefix="engine_cli_json_") as tmp:
        out_path = Path(tmp) / "validate_result.json"
        code, out, err = call_cli(
            ["-p", PLUGINS, "validate", DEMO, "--json-out", str(out_path)]
        )
        check(code == 0, f"validate --json-out 应 exit 0，实际 {code}；stderr：{err!r}")
        check(out_path.is_file(), f"结果文件应写出：{out_path}")
        payload = _read_json_file(out_path)
        check(
            set(payload) == {"ok", "errors", "warnings", "order"},
            f"validate 结果文件应恰好四字段：{sorted(payload)}",
        )
        check("nodes" not in payload and "resources" not in payload,
              f"validate 不应带 nodes/resources：{payload}")
        check(payload["ok"] is True, f"validate 结果 ok：{payload}")
        check(payload["order"] == _demo_order(), f"order 应为拓扑序：{payload['order']}")


def case_json_out_execution_failure():
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_cli_json_") as tmp:
        write_demo_data(tmp)
        flow = _write_broken_demo(tmp)
        out_path = Path(tmp) / "fail_run.json"
        code, out, err = _run_with_json_out(tmp, flow, out_path)
        check(code == 1, f"执行期失败应 exit 1，实际 {code}")
        check(out_path.is_file(), f"执行期失败也应写出结果文件：{out_path}")
        payload = _read_json_file(out_path)
        check(payload["ok"] is False and bool(payload["errors"]),
              f"结果文件应是 ok:false + errors：{payload}")
        check(payload["order"] == _demo_order(), f"失败时 order 保留拓扑序：{payload['order']}")
        check(
            [node["id"] for node in payload["nodes"]] == _demo_order()[:3],
            f"已执行节点 + 失败节点应到 n2，n3 之后不出现：{[node['id'] for node in payload['nodes']]}",
        )
        check(payload["nodes"][-1]["error"] is not None, "失败节点应带 error")


def case_json_out_validation_failure():
    with tempfile.TemporaryDirectory(prefix="engine_cli_json_") as tmp:
        bad = Path(tmp) / "bad.flow"
        bad.write_text(
            json.dumps(
                {"name": "bad", "nodes": [{"id": "n1", "plugin": "nope", "component": "X"}]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        out_path = Path(tmp) / "bad_result.json"
        code, out, err = call_cli(
            ["-p", PLUGINS, "run", str(bad), "--json-out", str(out_path)]
        )
        check(code == 1, f"校验失败应 exit 1，实际 {code}")
        check(out_path.is_file(), f"校验失败也应写出结果文件：{out_path}")
        payload = _read_json_file(out_path)
        check(payload["ok"] is False and bool(payload["errors"]),
              f"结果文件应是 ok:false + errors：{payload}")
        check(payload["nodes"] == [] and payload["order"] == [],
              f"校验失败时 nodes/order 都应为空：{payload}")


def case_json_out_atomic_no_leftovers():
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_cli_json_") as tmp:
        write_demo_data(tmp)
        out_path = Path(tmp) / "atomic_run.json"
        code, out, err = _run_with_json_out(tmp, DEMO, out_path)
        check(code == 0, f"原子性用例的 run 应 exit 0，实际 {code}；stderr：{err!r}")
        leftovers = [path.name for path in Path(tmp).glob("*.tmp-*")]
        check(leftovers == [], f"成功后不应残留原子写临时文件：{leftovers}")
        flow = _write_broken_demo(tmp)
        fail_path = Path(tmp) / "atomic_fail.json"
        code, out, err = _run_with_json_out(tmp, flow, fail_path)
        check(code == 1, f"原子性用例的失败 run 应 exit 1，实际 {code}")
        leftovers = [path.name for path in Path(tmp).glob("*.tmp-*")]
        check(leftovers == [], f"失败后不应残留原子写临时文件：{leftovers}")


def case_json_flag_rejected():
    code, out, err = call_cli(["-p", PLUGINS, "validate", DEMO, "--json"])
    check(code == 2, f"--json 旧参数应 rc2，实际 {code}；stderr：{err!r}")
    code, out, err = call_cli(["-p", PLUGINS, "plugins", "--json-out", "nope.json"])
    check(code == 2, f"plugins --json-out 应 rc2，实际 {code}；stderr：{err!r}")


def case_lenient_bad_plugin():
    with tempfile.TemporaryDirectory(prefix="engine_cli_lenient_") as tmp:
        root = Path(tmp)
        write_plugin(
            root, "baddir", {"components.py": plugin_source("baddir")}
        )  # 故意没有 __init__.py
        strict = call_cli(["-p", str(root), "validate", DEMO])
        lenient = call_cli(["-p", str(root), "--lenient", "validate", DEMO])
    check(strict[0] == 1, f"缺 __init__.py 时严格模式应 exit 1，实际 {strict[0]}")
    check(
        "[插件加载失败]" in strict[2] and "缺少 __init__.py" in strict[2],
        f"严格模式应报结构错误：{strict[2]!r}",
    )
    check(lenient[0] == 0, f"带 --lenient 应 exit 0，实际 {lenient[0]}；stderr：{lenient[2]!r}")
    check("[校验通过]" in lenient[1], f"--lenient 应继续完成校验：{lenient[1]!r}")


def case_lenient_conflict_still_hard():
    with tempfile.TemporaryDirectory(prefix="engine_cli_lenient_") as tmp:
        root = Path(tmp)
        dir_a = root / "a"
        dir_b = root / "b"
        write_plugin(
            dir_a, "dup", {"__init__.py": "", "components.py": plugin_source("dup")}
        )
        write_plugin(
            dir_b, "dup", {"__init__.py": "", "components.py": plugin_source("dup")}
        )
        code, out, err = call_cli(
            ["-p", str(dir_a), "-p", str(dir_b), "--lenient", "validate", DEMO]
        )
    check(code == 1, f"--lenient 下同名冲突仍应 exit 1，实际 {code}")
    check("插件名重复" in err, f"stderr 应报同名冲突：{err!r}")
    check(re.search(r"[A-Za-z]:[\\/]", err) is None, f"冲突文案不能含盘符路径：{err!r}")
    check("\\\\" not in err, f"冲突文案不能含 UNC 前缀：{err!r}")
    check(str(dir_a.resolve()) not in err, f"冲突文案不能含宿主机目录：{err!r}")
    check(str(dir_b.resolve()) not in err, f"冲突文案不能含宿主机目录：{err!r}")


def case_double_dash_rejects_options():
    """契约 §7 的 `--` 三条语义：

    1. `--` 之后只转义位置参数，-p / -e 跟在 `--` 之后是用法错误（rc2），
       不能被静默忽略、也不能被当成位置参数吞掉；
    2. `--` 放到子命令之前同样是用法错误（rc2）；
    3. `--` 仍能把以 - 开头的位置参数转义出来（一刀切禁用也是错的）。

    这些用例都红在 argv 解析，不在目录内容，所以临时目录 mkdir 出来即可，不用写插件。
    """
    with tempfile.TemporaryDirectory(prefix="engine_cli_dashdash_") as tmp:
        escaped_dir = Path(tmp) / "escaped_plugins"
        escaped_dir.mkdir()
        # (说明, argv, stderr 必须出现的片段)；rc2 + usage 是所有用例的公共断言。
        cases = [
            (
                "plugins 后 -- -p",
                ["-p", PLUGINS, "plugins", "--", "-p", str(escaped_dir)],
                ("unrecognized arguments",),
            ),
            (
                "run 后 -- -e",
                ["-p", PLUGINS, "run", DEMO, "--", "-e", "A=1"],
                ("unrecognized arguments",),
            ),
            (
                "validate 后 -- -p",
                ["-p", PLUGINS, "validate", DEMO, "--", "-p", str(escaped_dir)],
                ("unrecognized arguments",),
            ),
            (
                "run 后 -- -p=",
                ["-p", PLUGINS, "run", "--", "-p=" + PLUGINS, DEMO],
                # 报的多余参数是 DEMO（-p 被 `--` 转义成位置参数后，DEMO 才是多出来的那个），
                # 说明这是局部多余参数，而不是整个 argv 被拒绝。
                ("unrecognized arguments", DEMO),
            ),
            (
                "-- 在子命令前",
                ["-p", PLUGINS, "--", "validate", DEMO],
                ("invalid choice",),
            ),
            (
                "-- 在最前",
                ["--", "validate"],
                ("invalid choice",),
            ),
        ]
        results = [(label, markers, call_cli(argv)) for label, argv, markers in cases]
        # 阳性对照组：切到临时目录跑，保证 -x.json 一定不存在，读取失败与工作目录无关。
        previous = os.getcwd()
        os.chdir(tmp)
        try:
            escaped = call_cli(["-p", PLUGINS, "run", "--", "-x.json"])
        finally:
            os.chdir(previous)
    for label, markers, (code, out, err) in results:
        check(code == 2, f"{label} 应 rc2，实际 {code}；stdout：{out!r}")
        check("usage:" in err, f"{label} 应报用法错误（argparse usage）：{err!r}")
        for marker in markers:
            check(marker in err, f"{label} 的 stderr 应含 {marker!r}：{err!r}")
    check(
        escaped[0] == 1,
        f"`--` 转义的位置参数应进入读取阶段（exit 1），实际 {escaped[0]}；"
        f"stderr：{escaped[2]!r}",
    )
    check(
        "[读取失败]" in escaped[2],
        f"stderr 缺少 [读取失败]，-- 没能把 -x.json 转义成位置参数：{escaped[2]!r}",
    )
    check(
        "-x.json" in escaped[2],
        f"报错应指向被转义的位置参数 -x.json：{escaped[2]!r}",
    )


def case_long_option_spellings():
    """契约 §7：--plugins-dir / --env 长写法与 -p / -e 短写法等价。"""
    before = call_cli(["--plugins-dir", PLUGINS, "plugins"])
    after = call_cli(["plugins", "--plugins-dir", PLUGINS])
    check(
        before[0] == 0,
        f"--plugins-dir 写在子命令前应 exit 0，实际 {before[0]}；stderr：{before[2]!r}",
    )
    check(
        after[0] == 0,
        f"--plugins-dir 写在子命令后应 exit 0，实际 {after[0]}；stderr：{after[2]!r}",
    )
    check(before[1] == after[1], "--plugins-dir 前后两种写法的输出应一致")
    check(
        "dataio" in before[1],
        f"--plugins-dir 指定的目录应被扫描到：{before[1]!r}",
    )
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_cli_env_") as tmp:
        _write_env_probe(tmp)
        wf = _env_probe_workflow(tmp, "envlong")
        # --plugins-dir 与 --env 都用长写法：插件探针从 tmp 加载，A 只能来自 --env。
        code, out, err = call_cli(
            ["--plugins-dir", tmp, "run", "--env", "A=1", str(wf)]
        )
        dump = _read_env_dump(out) if "ENVDUMP " in out else {}
    check(code == 0, f"--env 长写法应 exit 0，实际 {code}；stderr：{err!r}")
    check(
        dump.get("A") == "1",
        f"--env A=1 没有生效，实际 A={dump.get('A')!r}",
    )


def case_missing_default_dir_is_silent():
    """安装成 wheel 后没有仓库级 plugins/：默认目录缺失不应告警，只加载内置 std。"""
    original = cli_mod.DEFAULT_DIR
    with tempfile.TemporaryDirectory(prefix="engine_cli_default_") as tmp:
        cli_mod.DEFAULT_DIR = Path(tmp) / "no_such_plugins"
        try:
            code, out, err = call_cli(["plugins"])
        finally:
            cli_mod.DEFAULT_DIR = original
    check(code == 0, f"默认目录缺失时 plugins 应 exit 0，实际 {code}；stderr：{err!r}")
    check(err == "", f"默认目录缺失不应打印警告：{err!r}")
    check("std" in out, f"内置 std 应始终加载：{out!r}")
    check("dataio" not in out, f"默认目录缺失时不应加载仓库插件：{out!r}")


CASES = [
    ("_force_utf8 调用 reconfigure(utf-8, replace)", case_force_utf8_reconfigure),
    ("_force_utf8 对没有 reconfigure 的流不抛异常", case_force_utf8_without_reconfigure),
    ("validate 好文件 exit 0", case_validate_ok),
    ("validate 坏文件 exit 1", case_validate_bad),
    ("run 好文件 exit 0 且输出含节点", case_run_ok),
    ("run 坏文件 exit 1", case_run_bad),
    ("不存在的文件 exit 1", case_missing_file),
    ("非法 JSON 文件 exit 1", case_invalid_json_file),
    ("插件目录不存在 exit 0 + 警告", case_missing_plugins_dir),
    ("-p 写在子命令前后输出一致", case_plugins_dir_before_after),
    ("-p 在子命令前后混写两边都扫描", case_plugins_dir_mixed),
    ("-e 写在子命令前后结果一致", case_env_option_before_after),
    ("-e 混写合并且同名后者覆盖", case_env_option_mixed_order),
    ("-e 在三个子命令后都被接受", case_env_option_after_all_subcommands),
    ("-e 缺 = 时 exit 1（带/不带 --json-out）", case_env_option_invalid),
    ("env 三级优先级：命令行 > 工作流 > 启动值", case_env_priority),
    ("plugins 子命令列出插件与组件", case_plugins_command),
    ("--json-out run 成功写五字段", case_json_out_run_ok),
    ("--json-out validate 成功写四字段", case_json_out_validate_ok),
    ("--json-out 执行期失败也写文件", case_json_out_execution_failure),
    ("--json-out 校验失败写空 nodes/order", case_json_out_validation_failure),
    ("--json-out 原子写无 *.tmp-* 残留", case_json_out_atomic_no_leftovers),
    ("--json 旧参数与 plugins --json-out 均 rc2", case_json_flag_rejected),
    ("--lenient 缺 __init__.py：严格 rc1 / 宽容 rc0", case_lenient_bad_plugin),
    ("--lenient 同名冲突仍 rc1 且文案无绝对路径", case_lenient_conflict_still_hard),
    ("-- 语义：后置 -p/-e 与前置 -- 均 rc2，位置参数仍可转义", case_double_dash_rejects_options),
    ("--plugins-dir / --env 长写法与短写法等价", case_long_option_spellings),
    ("默认插件目录缺失时不告警（wheel 安装态）", case_missing_default_dir_is_silent),
]


def main():
    return run_cases("cli", CASES)


if __name__ == "__main__":
    sys.exit(main())
