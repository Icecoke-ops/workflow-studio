"""通用预测：任何符合 std_1.0@model 契约的模型都能接。"""

from engine.api import Component
from engine.stdtypes import check_array


class PredictModel(Component):
    name = "PredictModel"
    title = "通用预测"
    desc = "用模型给特征矩阵算出每行的预测值"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {
            "model": {"types": ["std_1.0@model"], "required": True, "title": "模型"},
            "x": {"types": ["std_1.0@array"], "required": True, "title": "特征矩阵"},
        }

    @staticmethod
    def output_schema():
        return {"predictions": {"type": "std_1.0@array", "title": "预测值"}}

    def __init__(self, config):
        pass

    def invoke(self, model, x):
        import numpy as np

        check_array(x)
        try:
            values = model.predict(x)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"预测失败：{exc}") from exc
        predictions = np.asarray(values).reshape(-1, 1)
        if predictions.shape[0] != x.shape[0]:
            raise ValueError(
                f"预测行数 {predictions.shape[0]} 与特征行数 {x.shape[0]} 不一致"
            )
        return {"predictions": check_array(predictions)}
