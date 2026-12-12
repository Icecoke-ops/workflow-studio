"""回归指标评估：真实值与预测值按行序一一对应。"""

from iceengine.public import Component, check_array

_ALLOWED = ("mse", "rmse", "mae", "r2", "mape")


def _require_finite(name, column):
    """指标计算前挡掉 NaN/inf：sklearn 遇到它们只会返回 NaN 指标或打警告。"""
    import numpy as np

    bad = int((~np.isfinite(column)).sum())
    if bad:
        raise ValueError(
            f"{name} 含 {bad} 个非有限值（NaN/inf）；请先清洗或剔除这些行再评估"
        )


class EvaluateRegression(Component):
    name = "EvaluateRegression"
    title = "回归评估"
    desc = "对比真实值和预测值，算出回归误差指标"

    @staticmethod
    def config_schema():
        return {
            "metrics": {
                "type": "array",
                "title": "指标",
                "desc": "要计算的指标名数组，默认全部；mape 为比例（0.1 表示 10%）",
                "default": list(_ALLOWED),
                "min": 1,
            }
        }

    @staticmethod
    def input_schema():
        return {
            "y_true": {
                "types": ["std_1.0@array"],
                "required": True,
                "title": "真实值",
            },
            "y_pred": {
                "types": ["std_1.0@array"],
                "required": True,
                "title": "预测值",
            },
        }

    @staticmethod
    def output_schema():
        return {
            "metrics": {"type": "std_1.0@table", "title": "指标表（metric / value）"}
        }

    def __init__(self, config):
        self.metrics = list(config["metrics"])
        unknown = [metric for metric in self.metrics if metric not in _ALLOWED]
        if unknown:
            raise ValueError(f"未知指标 {unknown}（可选：{list(_ALLOWED)}）")

    def invoke(self, y_true, y_pred):
        check_array(y_true)
        check_array(y_pred)
        if y_true.shape[1] != 1:
            raise ValueError(f"y_true 需要 1 列（当前 {y_true.shape[1]} 列）")
        if y_pred.shape[1] != 1:
            raise ValueError(f"y_pred 需要 1 列（当前 {y_pred.shape[1]} 列）")
        if y_true.shape[0] != y_pred.shape[0]:
            raise ValueError(
                f"行数不一致：真实值 {y_true.shape[0]} 行，预测值 {y_pred.shape[0]} 行；"
                "预测必须来自同一批行"
            )
        true = y_true[:, 0]
        pred = y_pred[:, 0]
        _require_finite("y_true", true)
        _require_finite("y_pred", pred)
        if "r2" in self.metrics and true.shape[0] < 2:
            # 只有 1 个样本时 sklearn 的 r2 无定义，返回 NaN 并打警告，不能当成功结果。
            raise ValueError(
                f"r2 至少需要 2 个样本，当前 {true.shape[0]} 个；"
                "请补充样本，或从 metrics 里去掉 r2"
            )
        values = {metric: self._compute(metric, true, pred) for metric in self.metrics}

        import pandas as pd

        table = pd.DataFrame(
            {"metric": self.metrics, "value": [values[m] for m in self.metrics]}
        )
        return {"metrics": table}

    def _compute(self, metric, y_true, y_pred):
        from sklearn import metrics

        if metric == "mse":
            return float(metrics.mean_squared_error(y_true, y_pred))
        if metric == "rmse":
            return float(metrics.mean_squared_error(y_true, y_pred)) ** 0.5
        if metric == "mae":
            return float(metrics.mean_absolute_error(y_true, y_pred))
        if metric == "r2":
            return float(metrics.r2_score(y_true, y_pred))
        zeros = int((y_true == 0).sum())
        if zeros:
            # mape 的分母是真实值，含 0 时结果无意义；宁可报错也不悄悄换分母。
            raise ValueError(
                f"mape 无法计算：真实值有 {zeros} 个 0；"
                "请改用 mae / rmse，或从 metrics 里去掉 mape"
            )
        return float(metrics.mean_absolute_percentage_error(y_true, y_pred))
