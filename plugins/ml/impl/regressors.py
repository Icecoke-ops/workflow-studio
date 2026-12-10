"""5 个回归模型组件：一个模型一个组件，不做「下拉选模型」。"""

from iceengine.public import Component
from ml.impl.model import SklearnModel


class _Regressor(Component):
    sklearn_module = ""
    sklearn_name = ""
    param_names = ()
    param_space = {}

    @staticmethod
    def input_schema():
        return {
            "x": {"types": ["std_1.0@array"], "required": True, "title": "特征矩阵"},
            "y": {"types": ["std_1.0@array"], "required": True, "title": "目标向量"},
        }

    @staticmethod
    def output_schema():
        return {"model": {"type": "std_1.0@model", "title": "模型"}}

    def __init__(self, config):
        self.estimator_cls = _estimator_class(self.sklearn_module, self.sklearn_name)
        self.params = {
            name: config[name]
            for name in self.param_names
            if config.get(name) is not None
        }
        self.space = dict(self.param_space)

    def invoke(self, x, y):
        model = SklearnModel(self.estimator_cls, self.params, self.space)
        return {"model": model.fit(x, y)}


def _estimator_class(module, name):
    import importlib

    return getattr(importlib.import_module(f"sklearn.{module}"), name)


class LinearRegression(_Regressor):
    name = "LinearRegression"
    title = "线性回归"
    desc = "拟合线性关系并输出回归模型"
    sklearn_module = "linear_model"
    sklearn_name = "LinearRegression"
    param_names = ("fit_intercept",)

    @staticmethod
    def config_schema():
        return {
            "fit_intercept": {
                "type": "boolean",
                "title": "拟合截距",
                "desc": "取消则强制直线过原点",
                "default": True,
            }
        }


class Ridge(_Regressor):
    name = "Ridge"
    title = "岭回归"
    desc = "拟合线性关系并抑制过拟合，输出回归模型"
    sklearn_module = "linear_model"
    sklearn_name = "Ridge"
    param_names = ("alpha", "fit_intercept")
    param_space = {
        "alpha": {
            "kind": "float",
            "low": 1e-4,
            "high": 100.0,
            "log": True,
            "title": "正则强度",
        },
    }

    @staticmethod
    def config_schema():
        return {
            "alpha": {
                "type": "number",
                "title": "正则强度",
                "desc": "越大正则越强；0 等价于普通最小二乘",
                "default": 1.0,
                "min": 0,
                "step": 0.1,
            },
            "fit_intercept": {
                "type": "boolean",
                "title": "拟合截距",
                "desc": "取消则不拟合截距",
                "default": True,
            },
        }


class Lasso(_Regressor):
    name = "Lasso"
    title = "Lasso 回归"
    desc = "拟合线性关系并淘汰不重要的特征，输出回归模型"
    sklearn_module = "linear_model"
    sklearn_name = "Lasso"
    param_names = ("alpha", "max_iter")
    param_space = {
        "alpha": {
            "kind": "float",
            "low": 1e-5,
            "high": 10.0,
            "log": True,
            "title": "正则强度",
        },
    }

    @staticmethod
    def config_schema():
        return {
            "alpha": {
                "type": "number",
                "title": "正则强度",
                "desc": "越大被压成 0 的系数越多",
                "default": 1.0,
                "min": 0,
                "step": 0.1,
            },
            "max_iter": {
                "type": "integer",
                "title": "最大迭代次数",
                "desc": "坐标下降的迭代上限",
                "default": 1000,
                "min": 1,
            },
        }


class RandomForestRegressor(_Regressor):
    name = "RandomForestRegressor"
    title = "随机森林回归"
    desc = "拟合复杂的非线性关系，输出回归模型"
    sklearn_module = "ensemble"
    sklearn_name = "RandomForestRegressor"
    param_names = ("n_estimators", "max_depth", "random_state")
    param_space = {
        "n_estimators": {
            "kind": "int",
            "low": 50,
            "high": 500,
            "title": "树的数量",
        },
        "max_depth": {
            "kind": "choice",
            "values": [None, 3, 5, 8, 12, 20],
            "title": "最大深度",
        },
        "min_samples_split": {
            "kind": "int",
            "low": 2,
            "high": 20,
            "title": "最小分裂样本数",
        },
        "min_samples_leaf": {
            "kind": "int",
            "low": 1,
            "high": 10,
            "title": "叶节点最小样本数",
        },
        "max_features": {
            "kind": "choice",
            "values": ["sqrt", "log2", 1.0],
            "title": "分裂特征数",
        },
    }

    @staticmethod
    def config_schema():
        return {
            "n_estimators": {
                "type": "integer",
                "title": "树的数量",
                "desc": "越多越稳、也越慢",
                "default": 100,
                "min": 1,
            },
            "max_depth": {
                "type": "integer",
                "title": "最大深度",
                "desc": "留空表示不限制",
                "min": 1,
            },
            "random_state": {
                "type": "integer",
                "title": "随机种子",
                "desc": "固定后每次训练结果一致",
            },
        }


class GradientBoostingRegressor(_Regressor):
    name = "GradientBoostingRegressor"
    title = "梯度提升回归"
    desc = "逐棵拟合残差，输出能抓住复杂非线性关系的回归模型"
    sklearn_module = "ensemble"
    sklearn_name = "GradientBoostingRegressor"
    param_names = ("n_estimators", "learning_rate", "max_depth")
    param_space = {
        "n_estimators": {
            "kind": "int",
            "low": 50,
            "high": 500,
            "title": "提升轮数",
        },
        "learning_rate": {
            "kind": "float",
            "low": 0.01,
            "high": 0.3,
            "log": True,
            "title": "学习率",
        },
        "max_depth": {
            "kind": "int",
            "low": 2,
            "high": 6,
            "title": "最大深度",
        },
        "subsample": {
            "kind": "float",
            "low": 0.6,
            "high": 1.0,
            "title": "行采样比例",
        },
        "max_features": {
            "kind": "choice",
            "values": ["sqrt", "log2", 1.0],
            "title": "分裂特征数",
        },
    }

    @staticmethod
    def config_schema():
        return {
            "n_estimators": {
                "type": "integer",
                "title": "树的数量",
                "desc": "提升轮数，越多越慢",
                "default": 100,
                "min": 1,
            },
            "learning_rate": {
                "type": "number",
                "title": "学习率",
                "desc": "每棵树贡献的缩放，越小需要越多轮",
                "default": 0.1,
                "min": 0.01,
                "step": 0.01,
            },
            "max_depth": {
                "type": "integer",
                "title": "最大深度",
                "desc": "单棵树深度上限",
                "default": 3,
                "min": 1,
            },
        }
