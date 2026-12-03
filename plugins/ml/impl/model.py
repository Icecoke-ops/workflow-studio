"""插件内的 sklearn 模型对象，作为 ``std_1.0@model`` 的载体。"""

from engine.api import PredictorModel
from engine.stdtypes import check_array


class SklearnModel(PredictorModel):
    def __init__(self, estimator):
        self.estimator = estimator

    def predict(self, matrix):
        check_array(matrix)
        return self.estimator.predict(matrix)

    def __repr__(self):
        return f"SklearnModel({type(self.estimator).__name__})"
