"""搜索组件的共用骨架：输入校验、模型克隆、打分缓存与结果输出。"""

import math
import time

import pandas as pd

from iceengine.public import Component, SearchableModel, check_array, check_search_space

from search.impl.metrics import score as metric_score
from search.impl.space import genome_key, format_value


METRICS = ("r2", "neg_rmse", "neg_mae", "mape")
FAILURE_SAMPLES = 3  # 全失败时附上前几次原因，别只报一个次数


def common_config_schema():
    return {
        "metric": {
            "type": "enum",
            "choices": list(METRICS),
            "default": "r2",
            "title": "评分指标",
            "desc": "统一“越大越好”；neg_rmse / neg_mae 是取负后的值，mape 只在目标非零处计算",
        },
        "seed": {
            "type": "integer",
            "title": "随机种子",
            "desc": "固定后同一份数据、同一套参数可复现",
            "default": 42,
        },
        "max_seconds": {
            "type": "number",
            "title": "最长耗时（秒）",
            "desc": "0 表示不限制；到点后返回当前最优结果",
            "default": 0,
            "min": 0,
        },
    }


class _SearchBase(Component):
    """所有启发式搜索共用的输入/输出与打分逻辑。"""

    @staticmethod
    def input_schema():
        return {
            "model": {
                "types": ["std_1.0@model"],
                "required": True,
                "title": "可搜参模型",
                "desc": "必须实现 SearchableModel；搜索算法会 clone 它并重新训练",
            },
            "x_train": {"types": ["std_1.0@array"], "required": True, "title": "训练特征"},
            "y_train": {"types": ["std_1.0@array"], "required": True, "title": "训练目标"},
            "x_valid": {"types": ["std_1.0@array"], "required": True, "title": "验证特征"},
            "y_valid": {"types": ["std_1.0@array"], "required": True, "title": "验证目标"},
        }

    @staticmethod
    def output_schema():
        return {
            "model": {"type": "std_1.0@model", "title": "最优模型"},
            "best_params": {"type": "std_1.0@table", "title": "最优参数"},
            "history": {"type": "std_1.0@table", "title": "搜索历史"},
            "best_score": {"type": "std_1.0@number", "title": "最优分数"},
        }

    def __init__(self, config):
        self.config = config
        self.model = None
        self.space = {}
        self.x_train = None
        self.y_train = None
        self.x_valid = None
        self.y_valid = None
        self.metric = "r2"
        self.rng = None
        self.deadline = None
        self.evaluations = 0
        self.cache = {}
        self.history = []
        self.failures = 0
        self.failure_reasons = []
        self.best_score = -math.inf
        self.best_params = None
        self.best_model = None

    def invoke(self, model, x_train, y_train, x_valid, y_valid):
        self._prepare(model, x_train, y_train, x_valid, y_valid)
        self.search()
        return self._result()

    def _prepare(self, model, x_train, y_train, x_valid, y_valid):
        import random

        if not isinstance(model, SearchableModel):
            raise ValueError(
                f"模型 {type(model).__name__} 不支持参数搜索：必须实现 SearchableModel"
            )
        for name, value in (
            ("x_train", x_train),
            ("y_train", y_train),
            ("x_valid", x_valid),
            ("y_valid", y_valid),
        ):
            check_array(value)
            if value.ndim != 2:
                raise ValueError(f"{name} 必须是二维数组")
        if y_train.shape[1] != 1 or y_valid.shape[1] != 1:
            raise ValueError("y_train / y_valid 必须只有 1 列")
        if x_train.shape[0] != y_train.shape[0]:
            raise ValueError(f"训练集行数不一致：x {x_train.shape[0]}，y {y_train.shape[0]}")
        if x_valid.shape[0] != y_valid.shape[0]:
            raise ValueError(f"验证集行数不一致：x {x_valid.shape[0]}，y {y_valid.shape[0]}")
        if x_train.shape[1] != x_valid.shape[1]:
            raise ValueError(f"训练/验证特征数不一致：{x_train.shape[1]} vs {x_valid.shape[1]}")

        context = {
            "n_features": int(x_train.shape[1]),
            "n_samples": int(x_train.shape[0]),
        }
        space = check_search_space(model.search_space(context))
        self.model = model
        self.space = space
        self.x_train = x_train
        self.y_train = y_train
        self.x_valid = x_valid
        self.y_valid = y_valid
        self.metric = self.config["metric"]
        self.rng = random.Random(self.config["seed"])
        limit = float(self.config.get("max_seconds") or 0)
        self.deadline = time.monotonic() + limit if limit > 0 else None
        self.evaluations = 0
        self.cache = {}
        self.history = []
        self.failures = 0
        self.failure_reasons = []
        self.best_score = -math.inf
        self.best_params = None
        self.best_model = None

    def evaluate(self, params):
        key = genome_key(params)
        if key in self.cache:
            return self.cache[key]
        # 预算按“候选”而不是“代”来卡：一代就是 population 次训练，只在代首
        # 检查会让一轮慢模型把所有剩余时间烧光。到点后返回未得分占位，调用方
        # 的轮循环随即退出，历史里最多留下一轮不完整的记录。
        # 第一个候选不受限：预算极小时也要有“当前最优”可返回。
        if self.evaluations and not self.time_left():
            return -math.inf
        self.evaluations += 1
        score = -math.inf
        candidate = None
        try:
            candidate = self.model.with_params(**params).fit(
                self.x_train, self.y_train
            )
            prediction = candidate.predict(self.x_valid)
            value = metric_score(self.metric, self.y_valid, prediction)
            if math.isfinite(value):
                score = float(value)
        except Exception as exc:
            self.failures += 1
            if len(self.failure_reasons) < FAILURE_SAMPLES:
                reason = f"{type(exc).__name__}: {exc}"
                self.failure_reasons.append(reason[:200])
        self.cache[key] = score
        if score > self.best_score:
            self.best_score = score
            self.best_params = dict(params)
            self.best_model = candidate
        return score

    def time_left(self):
        return self.deadline is None or time.monotonic() < self.deadline

    def log(self, iteration, scores):
        finite = [value for value in scores if math.isfinite(value)]
        if finite:
            best = max(finite)
            worst = min(finite)
            mean = sum(finite) / len(finite)
        else:
            best = worst = mean = None
        self.history.append(
            {
                "iteration": int(iteration),
                "best": best,
                "mean": mean,
                "worst": worst,
            }
        )

    def _result(self):
        if self.best_model is None or self.best_params is None:
            detail = ""
            if self.failure_reasons:
                detail = "；前几次失败：" + "；".join(self.failure_reasons)
            raise ValueError(
                "所有候选参数都训练失败"
                f"（失败 {self.failures} 次）{detail}；请检查模型参数空间与数据"
            )
        best_params = pd.DataFrame(
            {
                "param": list(self.space),
                "value": [format_value(self.best_params.get(name)) for name in self.space],
            }
        )
        return {
            "model": self.best_model,
            "best_params": best_params,
            "history": pd.DataFrame(
                self.history,
                columns=["iteration", "best", "mean", "worst"],
            ),
            "best_score": float(self.best_score),
        }
