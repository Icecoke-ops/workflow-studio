"""feature 插件组件测试：独热编码与数组标准化。

直接运行：python tests/test_feature.py
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import check, expect_raises, get_registry, invoke, run_cases


# ---- OneHotEncode ----

def case_onehot_basic():
    frame = pd.DataFrame({"c": ["a", "b", "a"], "v": [1, 2, 3]})
    table = invoke(
        get_registry(), "feature", "OneHotEncode", {"columns": ["c"]}, data=frame
    )["table"]
    check(
        list(table.columns) == ["v", "c_a", "c_b"],
        f"编码列应追加在末尾且原列被删：{list(table.columns)}",
    )
    check(table["c_a"].tolist() == [1, 0, 1], f"c_a 编码不对：{table['c_a'].tolist()}")
    check(table["c_b"].tolist() == [0, 1, 0], f"c_b 编码不对：{table['c_b'].tolist()}")
    check(
        table["c_a"].dtype == np.int8 and table["c_b"].dtype == np.int8,
        f"编码列应是 int8：{table['c_a'].dtype} / {table['c_b'].dtype}",
    )


def case_onehot_keep_original():
    frame = pd.DataFrame({"c": ["x", "y"]})
    table = invoke(
        get_registry(),
        "feature",
        "OneHotEncode",
        {"columns": ["c"], "keep_original": True},
        data=frame,
    )["table"]
    check(
        list(table.columns) == ["c", "c_x", "c_y"],
        f"keep_original 应保留原列：{list(table.columns)}",
    )
    check(table["c"].tolist() == ["x", "y"], "原列内容应保持不变")


def case_onehot_high_cardinality():
    values = [f"v{i}" for i in range(21)]
    expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "feature",
            "OneHotEncode",
            {"columns": ["c"]},
            data=pd.DataFrame({"c": values}),
        ),
        "21 个唯一值",
        "超过上限 20",
    )


def case_onehot_all_null_column():
    expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "feature",
            "OneHotEncode",
            {"columns": ["c"]},
            data=pd.DataFrame({"c": [None, None]}),
        ),
        "没有可编码的值",
        "c",
    )


def case_onehot_name_conflict():
    expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "feature",
            "OneHotEncode",
            {"columns": ["c"]},
            data=pd.DataFrame({"c": ["a"], "c_a": [1]}),
        ),
        "c_a",
        "与表里已有列冲突",
    )


def case_onehot_duplicate_columns():
    from iceengine.schema import fill_defaults

    entry = get_registry().get_component("feature", "OneHotEncode")
    config = fill_defaults(entry.config_schema, {"columns": ["c", "c"]})
    expect_raises(ValueError, lambda: entry.cls(config), "columns 里有重复列名", "c")


def case_onehot_missing_column():
    expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "feature",
            "OneHotEncode",
            {"columns": ["nope"]},
            data=pd.DataFrame({"c": ["a"]}),
        ),
        "列不存在",
        "nope",
        "可用",
    )


# ---- StandardScale ----

def case_standard_scale_mean_std():
    x = np.array([[1.0, 10.0], [2.0, 20.0], [3.0, 30.0], [4.0, 50.0]])
    scaled = invoke(get_registry(), "feature", "StandardScale", {}, x=x)["x"]
    check(scaled.shape == x.shape, f"形状不能变：{scaled.shape} vs {x.shape}")
    check(scaled.dtype.kind == "f", f"dtype 应是浮点：{scaled.dtype}")
    check(np.allclose(scaled.mean(axis=0), 0.0), f"每列均值应≈0：{scaled.mean(axis=0)}")
    check(np.allclose(scaled.std(axis=0), 1.0), f"每列标准差应≈1：{scaled.std(axis=0)}")
    # 线性变换保序：列内相对大小关系不变
    order = np.argsort(x[:, 1])
    check(
        np.array_equal(np.argsort(scaled[:, 1]), order),
        "标准化不应改变列内的大小顺序",
    )


def case_standard_scale_requires_array():
    expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "feature",
            "StandardScale",
            {},
            x=pd.DataFrame({"a": [1.0, 2.0]}),
        ),
        "需要 numpy.ndarray",
        "DataFrame",
    )


def case_onehot_nullable_keeps_zero():
    """nullable 整型列含 NA：不能崩，空值行保持全 0。"""
    frame = pd.DataFrame({"c": pd.Series([1, None, 2], dtype="Int64")})
    table = invoke(
        get_registry(), "feature", "OneHotEncode", {"columns": ["c"]}, data=frame
    )["table"]
    check(list(table.columns) == ["c_1", "c_2"], f"编码列不对：{list(table.columns)}")
    check(table["c_1"].tolist() == [1, 0, 0], f"c_1 编码不对：{table['c_1'].tolist()}")
    check(table["c_2"].tolist() == [0, 0, 1], f"c_2 编码不对：{table['c_2'].tolist()}")


CASES = [
    ("OneHotEncode 基本展开且原列被删", case_onehot_basic),
    ("OneHotEncode keep_original 保留原列", case_onehot_keep_original),
    ("OneHotEncode 高基数超过上限报错", case_onehot_high_cardinality),
    ("OneHotEncode 全空列报错", case_onehot_all_null_column),
    ("OneHotEncode 编码列名冲突报错", case_onehot_name_conflict),
    ("OneHotEncode columns 重复列名报错", case_onehot_duplicate_columns),
    ("OneHotEncode 缺列报错并给出可用列名", case_onehot_missing_column),
    ("OneHotEncode nullable 列含 NA 保持全 0", case_onehot_nullable_keeps_zero),
    ("StandardScale 形状不变且均值≈0 标准差≈1", case_standard_scale_mean_std),
    ("StandardScale 输入不是 ndarray 报错", case_standard_scale_requires_array),
]


def main():
    return run_cases("feature", CASES)


if __name__ == "__main__":
    sys.exit(main())
