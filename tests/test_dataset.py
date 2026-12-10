"""dataset 插件组件测试：表格拆 X/Y、训练测试切分、行序打乱。

直接运行：python tests/test_dataset.py
"""

import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import (
    check,
    expect_raises,
    get_registry,
    invoke,
    node,
    run_cases,
    run_workflow,
    source_node,
)


# ---- SplitXY：table -> x / y 两个 array ----

def _xy_frame():
    return pd.DataFrame({"a": [1, 2, 3], "b": [4, 5, 6], "t": [7, 8, 9]})


def case_split_xy_table_to_arrays():
    result = invoke(
        get_registry(),
        "dataset",
        "SplitXY",
        {"feature": ["b", "a"], "target": "t"},
        data=_xy_frame(),
    )
    x, y = result["x"], result["y"]
    check(isinstance(x, np.ndarray), f"x 必须是 ndarray：{type(x).__name__}")
    check(isinstance(y, np.ndarray), f"y 必须是 ndarray：{type(y).__name__}")
    check(x.shape == (3, 2), f"x 形状不对：{x.shape}")
    check(y.shape == (3, 1), f"y 形状不对：{y.shape}")
    check(x.tolist() == [[4, 1], [5, 2], [6, 3]], f"x 列顺序/数据不对：{x.tolist()}")
    check(y.tolist() == [[7], [8], [9]], f"y 数据不对：{y.tolist()}")


def case_split_xy_missing_column():
    expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "dataset",
            "SplitXY",
            {"feature": ["nope"], "target": "t"},
            data=_xy_frame(),
        ),
        "列不存在",
        "nope",
        "可用",
        "a",
    )


def case_split_xy_target_in_feature():
    expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "dataset",
            "SplitXY",
            {"feature": ["a", "t"], "target": "t"},
            data=_xy_frame(),
        ),
        "目标列 t",
        "不能同时出现在特征列里",
    )


def case_split_xy_duplicate_feature():
    exc = expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "dataset",
            "SplitXY",
            {"feature": ["a", "a"], "target": "t"},
            data=_xy_frame(),
        ),
        "重复",
        "a",
    )
    check("feature 里有重复列名" in str(exc), f"错误信息应说明 feature 重复：{exc}")


# ---- SplitTable：x / y 两入，四出 ----

def _split_arrays(total=100):
    x = np.arange(total, dtype="float64").reshape(-1, 1)
    y = 3.0 * x - 2.0
    return x, y


def case_split_table_proportion_and_seed():
    x, y = _split_arrays()
    config = {"test_size": 0.25, "seed": 7}
    first = invoke(get_registry(), "dataset", "SplitTable", config, x=x, y=y)
    second = invoke(get_registry(), "dataset", "SplitTable", config, x=x, y=y)
    check(first["x_train"].shape == (75, 1), f"x_train 行数不对：{first['x_train'].shape}")
    check(first["x_test"].shape == (25, 1), f"x_test 行数不对：{first['x_test'].shape}")
    check(first["y_train"].shape == (75, 1), f"y_train 行数不对：{first['y_train'].shape}")
    check(first["y_test"].shape == (25, 1), f"y_test 行数不对：{first['y_test'].shape}")
    for port in ("x_train", "x_test", "y_train", "y_test"):
        check(
            np.array_equal(first[port], second[port]),
            f"固定 seed 时 {port} 两次切分应完全一致",
        )


def case_split_table_rows_correspond():
    """四份输出必须来自同一组行位置：y = 3x - 2 在训练/测试集上都要成立。"""
    x, y = _split_arrays()
    out = invoke(
        get_registry(), "dataset", "SplitTable", {"test_size": 0.25, "seed": 7}, x=x, y=y
    )
    x_train = out["x_train"][:, 0]
    x_test = out["x_test"][:, 0]
    check(
        np.allclose(out["y_train"][:, 0], 3.0 * x_train - 2.0),
        "y_train 与 x_train 行不对应（两套切分顺序不一致）",
    )
    check(
        np.allclose(out["y_test"][:, 0], 3.0 * x_test - 2.0),
        "y_test 与 x_test 行不对应（两套切分顺序不一致）",
    )
    union = np.sort(np.concatenate([x_train, x_test]))
    check(
        np.array_equal(union, np.arange(100, dtype="float64")),
        f"四份输出应恰好覆盖全部行、不重不漏：{union[:5]}…{union[-5:]}",
    )
    check(
        not set(x_train.tolist()) & set(x_test.tolist()),
        "训练集与测试集的行不能重叠",
    )


def case_split_table_bad_test_size():
    """test_size 边界在构造期就报错，不要等到 invoke 拿到数据才报。"""
    from iceengine.schema import fill_defaults

    entry = get_registry().get_component("dataset", "SplitTable")
    for bad in (0, 1):
        config = fill_defaults(entry.config_schema, {"test_size": bad})
        expect_raises(ValueError, lambda c=config: entry.cls(c), "test_size")


def case_split_table_row_count_mismatch():
    x = np.arange(10, dtype="float64").reshape(-1, 1)
    y = np.arange(8, dtype="float64").reshape(-1, 1)
    expect_raises(
        ValueError,
        lambda: invoke(get_registry(), "dataset", "SplitTable", {}, x=x, y=y),
        "行数不一致",
        "10",
        "8",
    )


def case_split_table_too_small():
    x = np.array([[1.0]])
    y = np.array([[2.0]])
    expect_raises(
        ValueError,
        lambda: invoke(get_registry(), "dataset", "SplitTable", {}, x=x, y=y),
        "无法切分",
    )


def case_split_table_outputs_consumable():
    """四个输出端口都能被下游 array 组件消费，形状不被改坏。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataset_test_") as tmp:
        raw = {
            "name": "dataset-chain",
            "nodes": [
                source_node(tmp),
                node(
                    "n2",
                    "dataset",
                    "SplitXY",
                    {"feature": ["x"], "target": "y"},
                    {"data": {"from": "n1", "port": "table"}},
                ),
                node(
                    "n3",
                    "dataset",
                    "SplitTable",
                    {"test_size": 0.34, "seed": 1},
                    {
                        "x": {"from": "n2", "port": "x"},
                        "y": {"from": "n2", "port": "y"},
                    },
                ),
                node(
                    "n4",
                    "feature",
                    "StandardScale",
                    {},
                    {"x": {"from": "n3", "port": "x_train"}},
                ),
                node(
                    "n5",
                    "feature",
                    "StandardScale",
                    {},
                    {"x": {"from": "n3", "port": "x_test"}},
                ),
                node(
                    "n6",
                    "feature",
                    "StandardScale",
                    {},
                    {"x": {"from": "n3", "port": "y_train"}},
                ),
                node(
                    "n7",
                    "feature",
                    "StandardScale",
                    {},
                    {"x": {"from": "n3", "port": "y_test"}},
                ),
            ],
        }
        results = run_workflow(get_registry(), raw)
    # 3 行数据、test_size=0.34：n_test = round(1.02) = 1，训练 2 行。
    check(results["n4"].outputs["x"].shape == (2, 1), f"x_train 下游形状：{results['n4'].outputs['x'].shape}")
    check(results["n5"].outputs["x"].shape == (1, 1), f"x_test 下游形状：{results['n5'].outputs['x'].shape}")
    check(results["n6"].outputs["x"].shape == (2, 1), f"y_train 下游形状：{results['n6'].outputs['x'].shape}")
    check(results["n7"].outputs["x"].shape == (1, 1), f"y_test 下游形状：{results['n7'].outputs['x'].shape}")


# ---- ShuffleTable ----

def _shuffle_frame():
    return pd.DataFrame({"v": list(range(20))})


def case_shuffle_same_seed():
    frame = _shuffle_frame()
    first = invoke(get_registry(), "dataset", "ShuffleTable", {"seed": 5}, data=frame)
    second = invoke(get_registry(), "dataset", "ShuffleTable", {"seed": 5}, data=frame)
    check(
        first["table"].equals(second["table"]),
        "固定 seed 时两次打乱结果应完全一致",
    )
    check(
        sorted(first["table"]["v"].tolist()) == list(range(20)),
        "打乱不能丢失或改变行内容",
    )
    different = invoke(get_registry(), "dataset", "ShuffleTable", {"seed": 6}, data=frame)
    check(
        not first["table"]["v"].equals(different["table"]["v"]),
        "不同 seed 应产生不同的行序",
    )


def case_shuffle_index_reset():
    shuffled = invoke(
        get_registry(), "dataset", "ShuffleTable", {"seed": 3}, data=_shuffle_frame()
    )["table"]
    check(
        shuffled.index.tolist() == list(range(20)),
        f"打乱后索引应重置为 0..n-1：{shuffled.index.tolist()}",
    )


CASES = [
    ("SplitXY 表格拆成 x/y 数组", case_split_xy_table_to_arrays),
    ("SplitXY 缺列报错并给出可用列名", case_split_xy_missing_column),
    ("SplitXY 目标列出现在特征列里报错", case_split_xy_target_in_feature),
    ("SplitXY feature 重复列名报错", case_split_xy_duplicate_feature),
    ("SplitTable 比例正确且 seed 可复现", case_split_table_proportion_and_seed),
    ("SplitTable 四份输出行对行一一对应", case_split_table_rows_correspond),
    ("SplitTable test_size 边界在构造期报错", case_split_table_bad_test_size),
    ("SplitTable x/y 行数不一致报错", case_split_table_row_count_mismatch),
    ("SplitTable 数据不足两行报错", case_split_table_too_small),
    ("SplitTable 四个输出端口都能被下游消费", case_split_table_outputs_consumable),
    ("ShuffleTable 同种子一致且行内容不变", case_shuffle_same_seed),
    ("ShuffleTable 打乱后索引重置", case_shuffle_index_reset),
]


def main():
    return run_cases("dataset", CASES)


if __name__ == "__main__":
    sys.exit(main())
