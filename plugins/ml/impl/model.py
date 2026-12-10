"""插件内的 sklearn 模型对象，作为 ``std_1.0@model`` 的载体。"""

import copy

from iceengine.public import SearchableModel, check_array, check_search_space


class SklearnModel(SearchableModel):
    """可预测、可训练、也可被搜索算法调参的 sklearn 模型。

    ``estimator_cls`` 与 ``params`` 是模型的“配方”：``with_params(**覆盖)`` 生成未训练
    副本，``fit(x, y)`` 才训练并返回新对象；原规格永远不被修改。
    """

    def __init__(self, estimator_cls, params, space, estimator=None):
        self.estimator_cls = estimator_cls
        self.params = dict(params)
        self.space = check_search_space(space, allow_empty=True)
        self.estimator = estimator

    def get_params(self):
        return dict(self.params)

    def search_space(self, context=None):
        return copy.deepcopy(self.space)

    def with_params(self, **params):
        return SklearnModel(
            self.estimator_cls, {**self.params, **params}, self.space
        )

    def fit(self, x, y):
        check_array(x)
        check_array(y)
        if y.shape[1] != 1:
            raise ValueError(f"y 需要 1 列（当前 {y.shape[1]} 列）；请接目标矩阵")
        if x.shape[0] != y.shape[0]:
            raise ValueError(f"行数不一致：x {x.shape[0]} 行，y {y.shape[0]} 行")
        estimator = self.estimator_cls(**self.params)
        try:
            estimator.fit(x, y[:, 0])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{self.estimator_cls.__name__} 训练失败：{exc}") from exc
        return SklearnModel(self.estimator_cls, self.params, self.space, estimator)

    def predict(self, matrix):
        check_array(matrix)
        if self.estimator is None:
            raise ValueError("模型尚未训练")
        return self.estimator.predict(matrix)

    def __repr__(self):
        name = getattr(self.estimator_cls, "__name__", type(self).__name__)
        return f"SklearnModel({name})"
