"""iceengine.serialize 的边界测试：载荷形状、值类型降级、循环/超深/代理项、按行截断。

直接运行：python tests/test_serialize.py

serialize 只读 Execution 的一小撮属性，所以绝大多数用例用鸭子类型的假 execution，
results 里放真实的 NodeResult；最后一条用真实工作流跑一轮，锁住属性名不漂移。
max_rows / max_bytes 用平台真实取值（wfplatform/config.py 的 RESULT_MAX_ROWS/
RESULT_MAX_BYTES），但 serialize 本身不读配置，值由调用方传入。
"""

import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from iceengine import __version__ as ENGINE_VERSION
from iceengine import runner
from iceengine.registry import Registry
from iceengine.serialize import serialize
from iceengine.workflow import validate

from _harness import RUN_ID_RE, check, expect_raises, run_cases

MAX_ROWS = 100
MAX_BYTES = 1_000_000

TOP_KEYS = {"ok", "flow", "errors", "order", "nodes"}
FLOW_KEYS = {"name", "run_id", "engine", "started_at", "finished_at", "duration_ms"}
NODE_KEYS = {"id", "component", "ms", "outputs", "error"}


# ---- 假 Execution：只提供 serialize 读的属性 -------------------------------

class _Entry:
    def __init__(self, full_name):
        self.full_name = full_name


class _Node:
    def __init__(self, full_name="dataio.LoadCSV"):
        self.entry = _Entry(full_name)


class _Workflow:
    def __init__(self, name, node_ids):
        self.name = name
        self.nodes = {node_id: _Node() for node_id in node_ids}


class _Execution:
    def __init__(self, node_ids=("n1",), name="ser-test"):
        self.workflow = _Workflow(name, node_ids)
        self.order = list(node_ids)
        self.results = {}
        self.errors = {}
        self.run_id = "20261201-101010-abcd"
        self.started_at = datetime(2026, 12, 1, 10, 10, 10, 123000)
        self.finished_at = datetime(2026, 12, 1, 10, 10, 10, 456000)
        self.duration_ms = 12.3456


class _RunError(Exception):
    def __init__(self, message, node_id=None):
        super().__init__(message)
        self.node_id = node_id


class Point:
    def __str__(self):
        return "Point(1, 2)"


class LongText:
    def __str__(self):
        return "z" * 600


def ser_val(value, *, max_rows=MAX_ROWS, max_bytes=MAX_BYTES):
    execution = _Execution()
    execution.results["n1"] = runner.NodeResult({"out": value}, ms=1.5)
    payload = serialize(execution, max_rows=max_rows, max_bytes=max_bytes)
    return payload["nodes"][0]["outputs"]["out"]


def assert_utf8_json(value):
    """结果必须能按 UTF-8 编码成 JSON（孤立代理项没转义时这里就炸）。"""
    try:
        encoded = json.dumps(value, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AssertionError(f"结果不能按 UTF-8 编码：{exc}") from None
    check(bool(encoded), "序列化结果不应为空")
    return encoded


# ---- 载荷形状 -------------------------------------------------------------

def case_top_level_contract():
    execution = _Execution()
    execution.results["n1"] = runner.NodeResult({"out": {"a": 1}}, ms=1.567)
    payload = serialize(execution, max_rows=MAX_ROWS, max_bytes=MAX_BYTES)
    check(set(payload) == TOP_KEYS, f"顶层键不对：{sorted(payload)}")
    check(payload["ok"] is True, f"无错误时 ok 必须为 True：{payload['ok']!r}")
    check(payload["errors"] == [], f"无错误时 errors 必须为空列表：{payload['errors']}")
    check(payload["order"] == ["n1"], f"order 应照抄执行顺序：{payload['order']}")
    flow = payload["flow"]
    check(set(flow) == FLOW_KEYS, f"flow 键不对：{sorted(flow)}")
    check(flow["name"] == "ser-test", f"flow.name 不对：{flow['name']!r}")
    check(flow["run_id"] == "20261201-101010-abcd", f"run_id 不对：{flow['run_id']!r}")
    check(flow["engine"] == ENGINE_VERSION, f"engine 版本不对：{flow['engine']!r}")
    check(flow["duration_ms"] == 12.3, f"duration_ms 应四舍五入到 0.1：{flow['duration_ms']!r}")
    check(
        datetime.fromisoformat(flow["started_at"]) == execution.started_at,
        f"started_at 不是带毫秒的 ISO 时间：{flow['started_at']!r}",
    )
    check(
        datetime.fromisoformat(flow["finished_at"]) == execution.finished_at,
        f"finished_at 不是带毫秒的 ISO 时间：{flow['finished_at']!r}",
    )
    node = payload["nodes"][0]
    check(set(node) == NODE_KEYS, f"节点键不对：{sorted(node)}")
    check("status" not in node, "节点不能多出 status 键")
    check(node["id"] == "n1", f"节点 id 不对：{node['id']!r}")
    check(node["component"] == "dataio.LoadCSV", f"component 应是完整类型名：{node['component']!r}")
    check(node["ms"] == 1.57, f"节点耗时应四舍五入到 0.01：{node['ms']!r}")
    check(node["error"] is None, f"成功节点 error 必须为 None：{node['error']!r}")
    check(node["outputs"] == {"out": {"a": 1}}, f"outputs 不对：{node['outputs']}")


def case_error_from_execution_errors():
    execution = _Execution(node_ids=["n1", "n2"])
    execution.errors = {"n2": "boom"}
    payload = serialize(execution, max_rows=MAX_ROWS, max_bytes=MAX_BYTES)
    check(payload["ok"] is False, "有执行期错误时 ok 必须为 False")
    check(payload["errors"] == ["节点 n2：boom"], f"errors 口径不对：{payload['errors']}")
    check(
        [node["id"] for node in payload["nodes"]] == ["n2"],
        "只应保留有结果或失败的节点",
    )
    node = payload["nodes"][0]
    check(node["error"] == "boom", f"失败节点 error 不对：{node['error']!r}")
    check(node["outputs"] == {}, f"失败节点 outputs 应为空：{node['outputs']}")
    check(node["ms"] == 0.0, f"失败节点耗时应为 0.0：{node['ms']!r}")
    check(set(node) == NODE_KEYS, f"失败节点键不对：{sorted(node)}")


def case_error_from_run_once():
    execution = _Execution()
    payload = serialize(
        execution,
        _RunError("执行失败：炸了", node_id="n1"),
        max_rows=MAX_ROWS,
        max_bytes=MAX_BYTES,
    )
    check(payload["ok"] is False, "run_once 抛异常时 ok 必须为 False")
    check(
        payload["errors"] == ["执行失败：炸了"],
        f"run_once 异常应原文进 errors，不加节点前缀：{payload['errors']}",
    )
    node = payload["nodes"][0]
    check(node["id"] == "n1", f"失败节点 id 不对：{node['id']!r}")
    check(node["error"] == "执行失败：炸了", f"失败节点 error 不对：{node['error']!r}")


# ---- 值类型 ---------------------------------------------------------------

def case_primitives_and_tuple():
    out = ser_val([None, True, False, 0, -3, 2.5, "", "文本", (1, 2.5)])
    check(
        out == [None, True, False, 0, -3, 2.5, "", "文本", [1, 2.5]],
        f"基础值应原样透传，tuple 转 list：{out!r}",
    )
    check(isinstance(out[-1], list), "tuple 必须序列化成 list")


def case_non_finite_floats_null():
    out = ser_val([float("nan"), float("inf"), float("-inf"), 1.5])
    check(out == [None, None, None, 1.5], f"NaN/Inf 必须转 null：{out!r}")
    nested = ser_val({"x": float("nan")})
    check(nested == {"x": None}, f"嵌套的 NaN 也要转 null：{nested!r}")


def case_custom_object_repr():
    out = ser_val(Point())
    check(out == {"type": "repr", "value": "Point(1, 2)"}, f"自定义对象应转 repr：{out!r}")


def case_repr_truncated_to_500():
    out = ser_val(LongText())
    check(out["type"] == "repr", f"类型不对：{out['type']!r}")
    check(len(out["value"]) == 500, f"repr 应截到 500 字符：{len(out['value'])}")
    check(out["value"] == "z" * 500, "repr 截断后内容不对")


# ---- pandas / numpy -------------------------------------------------------

def case_dataframe_truncated():
    frame = pd.DataFrame({"x": range(150), "y": [float(i) for i in range(150)]})
    frame.loc[0, "y"] = float("nan")
    out = ser_val(frame)
    check(out["type"] == "DataFrame", f"类型不对：{out['type']!r}")
    check(out["rows"] == 150, f"rows 应为原始行数：{out['rows']!r}")
    check(out["columns"] == ["x", "y"], f"columns 不对：{out['columns']}")
    check(len(out["data"]) == MAX_ROWS, f"data 应只带 {MAX_ROWS} 行：{len(out['data'])}")
    check(out["truncated"] is True, "超过 max_rows 必须标 truncated")
    check(out["data"][0][0] == 0, f"应保留首行：{out['data'][0]!r}")
    check(out["data"][0][1] is None, f"NaN 单元格必须转 null：{out['data'][0]!r}")
    check(out["data"][-1][0] == MAX_ROWS - 1, f"应保留前 {MAX_ROWS} 行：{out['data'][-1]!r}")


def case_dataframe_not_truncated():
    out = ser_val(pd.DataFrame({"x": range(100)}))
    check(out["truncated"] is False, "恰好 100 行不应标截断")
    check(len(out["data"]) == 100, f"data 应带满 100 行：{len(out['data'])}")


def case_series():
    out = ser_val(pd.Series([i * 0.5 for i in range(150)], name="score"))
    check(out["type"] == "Series", f"类型不对：{out['type']!r}")
    check(out["name"] == "score", f"name 不对：{out['name']!r}")
    check(out["length"] == 150, f"length 应为原始长度：{out['length']!r}")
    check(len(out["data"]) == MAX_ROWS, f"data 应只带 {MAX_ROWS} 行：{len(out['data'])}")
    check(out["truncated"] is True, "超过 max_rows 必须标 truncated")
    check(out["data"][1] == 0.5, f"数据不对：{out['data'][:2]!r}")
    unnamed = ser_val(pd.Series([1]))
    check(unnamed["name"] is None, f"无名 Series 的 name 必须为 None：{unnamed['name']!r}")


def case_ndarray():
    out = ser_val(np.arange(300, dtype="float64").reshape(150, 2))
    check(out["type"] == "ndarray", f"类型不对：{out['type']!r}")
    check(out["shape"] == [150, 2], f"shape 不对：{out['shape']}")
    check(out["dtype"] == "float64", f"dtype 不对：{out['dtype']!r}")
    check(len(out["data"]) == MAX_ROWS, f"data 应只带 {MAX_ROWS} 行：{len(out['data'])}")
    check(out["data"][0] == [0.0, 1.0], f"首行数据不对：{out['data'][0]!r}")
    check(out["truncated"] is True, "超过 max_rows 必须标 truncated")


def case_ndarray_scalar():
    out = ser_val(np.array(3.5))
    check(out["shape"] == [], f"0 维数组的 shape 应为空列表：{out['shape']}")
    check(out["data"] == 3.5, f"0 维数组应直接给标量：{out['data']!r}")
    check(out["truncated"] is False, "0 维数组不应标截断")


def case_numpy_scalars():
    out = ser_val([np.int64(7), np.float64(2.5), np.bool_(True)])
    check(out == [7, 2.5, True], f"numpy 标量应转成原生值：{out!r}")
    check(
        [type(item) for item in out] == [int, float, bool],
        f"numpy 标量必须转成原生类型：{[type(item).__name__ for item in out]}",
    )


# ---- 循环 / 超深 ----------------------------------------------------------

def case_cycle_self_list():
    value = []
    value.append(value)
    out = ser_val(value)
    check(
        out == [{"type": "repr", "value": "<循环引用>"}],
        f"自引用 list 应标循环引用：{out!r}",
    )
    assert_utf8_json(out)


def case_cycle_self_dict():
    value = {}
    value["self"] = value
    out = ser_val(value)
    check(
        out == {"self": {"type": "repr", "value": "<循环引用>"}},
        f"自引用 dict 应标循环引用：{out!r}",
    )


def case_cycle_mixed():
    outer = []
    inner = {"outer": outer}
    outer.append(inner)
    out = ser_val(outer)
    check(
        out == [{"outer": {"type": "repr", "value": "<循环引用>"}}],
        f"list<->dict 混合环应标循环引用：{out!r}",
    )


def case_shared_reference_not_cycle():
    shared = {"k": [1, 2]}
    out = ser_val([shared, shared])
    check(
        out == [{"k": [1, 2]}, {"k": [1, 2]}],
        f"共享引用不是循环，两处都必须完整序列化：{out!r}",
    )


def case_deep_nesting_2000():
    value = "leaf"
    for _ in range(2000):
        value = [value]
    out = ser_val(value)
    depth = 0
    node = out
    while isinstance(node, list):
        depth += 1
        node = node[0]
    check(
        depth == 101,
        f"应在 MAX_DEPTH=100 后截断（100 层容器 + 第 101 层标记），实际 {depth} 层",
    )
    check(node == {"type": "repr", "value": "<嵌套过深>"}, f"截断标记不对：{node!r}")
    assert_utf8_json(out)


# ---- 孤立代理项 -----------------------------------------------------------

def case_lone_surrogate_value_and_key():
    out = ser_val({"\ud800": "\ud800"})
    check(out == {"\\ud800": "\\ud800"}, f"代理项应转成字面量：{out!r}")
    assert_utf8_json(out)


def case_lone_surrogate_dataframe_and_series():
    frame = pd.DataFrame({"\ud800": [1, 2]})
    out = ser_val(frame)
    check(out["columns"] == ["\\ud800"], f"DataFrame 列名代理项未转义：{out['columns']}")
    series = ser_val(pd.Series([1], name="\ud800"))
    check(series["name"] == "\\ud800", f"Series name 代理项未转义：{series['name']!r}")
    assert_utf8_json(out)
    assert_utf8_json(series)


# ---- 上限参数与按行截断 ---------------------------------------------------

def case_max_limits_required():
    execution = _Execution()
    expect_raises(
        TypeError,
        lambda: serialize(execution, max_bytes=MAX_BYTES),
        "max_rows",
    )
    expect_raises(
        TypeError,
        lambda: serialize(execution, max_rows=MAX_ROWS),
        "max_bytes",
    )


def case_max_bytes_shrinks_rows():
    rows = 5000
    long = "x" * 250
    frame = pd.DataFrame({"text": [f"{i:04d}-{long}" for i in range(rows)]})
    execution = _Execution()
    execution.results["n1"] = runner.NodeResult({"out": frame}, ms=1.5)
    payload = serialize(execution, max_rows=rows, max_bytes=MAX_BYTES)
    size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    table = payload["nodes"][0]["outputs"]["out"]
    check(size <= MAX_BYTES, f"收缩后仍超过 max_bytes：{size} > {MAX_BYTES}")
    check(table["rows"] == rows, f"rows 应保留原始行数：{table['rows']!r}")
    check(table["truncated"] is True, "按行收缩后必须标 truncated")
    check(
        len(table["data"]) < rows,
        f"data 行数应被缩小：{len(table['data'])}/{rows}",
    )
    check(
        table["data"][0][0].startswith("0000-"),
        f"收缩应保留前若干行：{table['data'][0][0][:12]!r}",
    )


# ---- 真实 Execution -------------------------------------------------------

def case_real_execution_roundtrip():
    with tempfile.TemporaryDirectory(prefix="engine_serialize_") as tmp:
        csv = Path(tmp) / "data.csv"
        csv.write_text("x,y\n1,2\n3,4\n", encoding="utf-8")
        raw = {
            "name": "ser-real",
            "nodes": [
                {
                    "id": "n1",
                    "plugin": "dataio",
                    "component": "LoadCSV",
                    "config": {"path": str(csv)},
                    "inputs": {},
                }
            ],
        }
        registry = Registry().load(ROOT / "plugins")
        report = validate(registry, raw)
        check(report.ok, f"工作流应校验通过：{report.errors}")
        execution = runner.prepare(registry, raw)
        try:
            runner.run_once(execution)
            payload = serialize(execution, max_rows=MAX_ROWS, max_bytes=MAX_BYTES)
        finally:
            execution.close()
    check(payload["ok"] is True, f"真实执行应成功：{payload['errors']}")
    check(
        RUN_ID_RE.match(payload["flow"]["run_id"]) is not None,
        f"run_id 形状不对：{payload['flow']['run_id']!r}",
    )
    check(payload["flow"]["name"] == "ser-real", f"flow.name 不对：{payload['flow']['name']!r}")
    node = payload["nodes"][0]
    check(node["component"] == "dataio.LoadCSV", f"component 不对：{node['component']!r}")
    table = node["outputs"]["table"]
    check(table["type"] == "DataFrame", f"输出类型不对：{table['type']!r}")
    check(table["rows"] == 2, f"输出行数不对：{table['rows']!r}")
    check(assert_utf8_json(payload), "真实执行结果必须能按 UTF-8 编码")


CASES = [
    ("顶层五键 / flow 六键 / 节点五键", case_top_level_contract),
    ("执行期错误：ok=false 且只保留失败节点", case_error_from_execution_errors),
    ("run_once 异常：原文进 errors 并标失败节点", case_error_from_run_once),
    ("基础值透传且 tuple 转 list", case_primitives_and_tuple),
    ("NaN/Inf 转 null", case_non_finite_floats_null),
    ("自定义对象转 repr", case_custom_object_repr),
    ("repr 截到 500 字符", case_repr_truncated_to_500),
    ("DataFrame 150 行截到 100 行", case_dataframe_truncated),
    ("DataFrame 恰好 100 行不误伤", case_dataframe_not_truncated),
    ("Series 截断与 name", case_series),
    ("ndarray 形状、dtype 与截断", case_ndarray),
    ("0 维 ndarray 给标量", case_ndarray_scalar),
    ("numpy 标量转原生类型", case_numpy_scalars),
    ("自引用 list 标 <循环引用>", case_cycle_self_list),
    ("自引用 dict 标 <循环引用>", case_cycle_self_dict),
    ("list<->dict 混合环标 <循环引用>", case_cycle_mixed),
    ("共享引用不误判成循环", case_shared_reference_not_cycle),
    ("2000 层嵌套截到 100 层", case_deep_nesting_2000),
    ("孤立代理项：值与 dict key", case_lone_surrogate_value_and_key),
    ("孤立代理项：DataFrame 列名与 Series name", case_lone_surrogate_dataframe_and_series),
    ("max_rows / max_bytes 必填", case_max_limits_required),
    ("超 1MB 按行缩到放得下", case_max_bytes_shrinks_rows),
    ("真实 Execution 跑通并序列化", case_real_execution_roundtrip),
]


def main():
    return run_cases("serialize", CASES)


if __name__ == "__main__":
    sys.exit(main())
