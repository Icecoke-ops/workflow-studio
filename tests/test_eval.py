"""eval 插件组件测试：回归指标表。

直接运行：python tests/test_eval.py
"""

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import check, expect_raises, get_registry, invoke, run_cases


def _arrays():
    y_true = np.array([[1.0], [2.0], [3.0], [4.0], [5.0]])
    y_pred = np.array([[1.1], [1.9], [3.2], [3.8], [5.0]])
    return y_true, y_pred


def _metrics(config=None, y_true=None, y_pred=None):
    true, pred = _arrays()
    return invoke(
        get_registry(),
        "eval",
        "EvaluateRegression",
        config or {},
        y_true=true if y_true is None else y_true,
        y_pred=pred if y_pred is None else y_pred,
    )["metrics"]


def case_metrics_match_hand_calc():
    result = _metrics()
    values = result.set_index("metric")["value"]

    y_true, y_pred = _arrays()
    y_true = y_true[:, 0]
    y_pred = y_pred[:, 0]
    residual = y_true - y_pred
    expected = {
        "mse": float(np.mean(residual**2)),
        "rmse": float(np.sqrt(np.mean(residual**2))),
        "mae": float(np.mean(np.abs(residual))),
        "r2": float(1.0 - np.sum(residual**2) / np.sum((y_true - y_true.mean()) ** 2)),
        "mape": float(np.mean(np.abs(residual / y_true))),
    }
    for metric, wanted in expected.items():
        check(metric in values.index, f"指标表缺少 {metric}：{list(values.index)}")
        actual = float(values[metric])
        check(
            abs(actual - wanted) <= 1e-9,
            f"{metric} 与手算不一致：{actual!r} vs {wanted!r}",
        )


def case_metrics_table_shape():
    result = _metrics()
    check(
        list(result.columns) == ["metric", "value"],
        f"指标表列名应为 metric / value：{list(result.columns)}",
    )
    check(len(result) == 5, f"默认应输出五项指标：{len(result)}")


def case_metrics_subset_keeps_order():
    result = _metrics({"metrics": ["r2", "mae"]})
    check(
        result["metric"].tolist() == ["r2", "mae"],
        f"只算指定指标且保持配置顺序：{result['metric'].tolist()}",
    )


def case_row_count_mismatch():
    y_true, y_pred = _arrays()
    expect_raises(
        ValueError,
        lambda: _metrics(y_true=y_true, y_pred=y_pred[:3]),
        "行数不一致",
        "5",
        "3",
    )


def case_mape_zero_target():
    y_true = np.array([[0.0], [1.0], [2.0]])
    y_pred = np.array([[0.1], [1.1], [2.1]])
    expect_raises(
        ValueError,
        lambda: _metrics(y_true=y_true, y_pred=y_pred),
        "mape",
        "0",
    )


def case_y_true_must_be_single_column():
    y_true, y_pred = _arrays()
    wide = np.hstack([y_true, y_true])
    expect_raises(
        ValueError,
        lambda: _metrics(y_true=wide, y_pred=y_pred),
        "y_true 需要 1 列",
        "2",
    )


def case_y_pred_must_be_single_column():
    y_true, y_pred = _arrays()
    wide = np.hstack([y_pred, y_pred])
    expect_raises(
        ValueError,
        lambda: _metrics(y_true=y_true, y_pred=wide),
        "y_pred 需要 1 列",
        "2",
    )


def case_unknown_metric_config():
    from iceengine.schema import fill_defaults

    entry = get_registry().get_component("eval", "EvaluateRegression")
    config = fill_defaults(entry.config_schema, {"metrics": ["nope"]})
    expect_raises(ValueError, lambda: entry.cls(config), "未知指标", "nope")


def case_single_sample_r2_raises():
    y_true = np.array([[1.0]])
    y_pred = np.array([[1.1]])
    expect_raises(
        ValueError,
        lambda: _metrics({"metrics": ["r2"]}, y_true=y_true, y_pred=y_pred),
        "r2 至少需要 2 个样本",
        "当前 1 个",
    )


def case_single_sample_mae_still_works():
    y_true = np.array([[1.0]])
    y_pred = np.array([[1.1]])
    result = _metrics({"metrics": ["mae"]}, y_true=y_true, y_pred=y_pred)
    check(result["metric"].tolist() == ["mae"], f"应只算 mae：{result['metric'].tolist()}")
    actual = float(result["value"][0])
    check(abs(actual - 0.1) <= 1e-9, f"单样本 mae 应为 0.1，实际 {actual!r}")


def case_nan_input_raises():
    y_true, y_pred = _arrays()
    with_nan = y_true.copy()
    with_nan[2, 0] = np.nan
    expect_raises(
        ValueError,
        lambda: _metrics(y_true=with_nan, y_pred=y_pred),
        "y_true 含 1 个非有限值",
        "NaN/inf",
    )


def case_inf_input_raises():
    y_true, y_pred = _arrays()
    with_inf = y_pred.copy()
    with_inf[0, 0] = np.inf
    with_inf[4, 0] = -np.inf
    expect_raises(
        ValueError,
        lambda: _metrics(y_true=y_true, y_pred=with_inf),
        "y_pred 含 2 个非有限值",
        "NaN/inf",
    )


CASES = [
    ("EvaluateRegression 五项指标与手算一致", case_metrics_match_hand_calc),
    ("EvaluateRegression 指标表 metric/value 两列", case_metrics_table_shape),
    ("EvaluateRegression 指标子集保持配置顺序", case_metrics_subset_keeps_order),
    ("EvaluateRegression 行数不一致报错", case_row_count_mismatch),
    ("EvaluateRegression mape 遇真实值 0 报错", case_mape_zero_target),
    ("EvaluateRegression y_true 非 1 列报错", case_y_true_must_be_single_column),
    ("EvaluateRegression y_pred 非 1 列报错", case_y_pred_must_be_single_column),
    ("EvaluateRegression 未知指标构造期报错", case_unknown_metric_config),
    ("EvaluateRegression 单样本算 r2 报错", case_single_sample_r2_raises),
    ("EvaluateRegression 单样本只算 mae 仍可用", case_single_sample_mae_still_works),
    ("EvaluateRegression 含 NaN 报错", case_nan_input_raises),
    ("EvaluateRegression 含 inf 报错", case_inf_input_raises),
]


def main():
    return run_cases("eval", CASES)


if __name__ == "__main__":
    sys.exit(main())
