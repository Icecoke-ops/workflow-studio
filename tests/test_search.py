"""参数搜索插件测试：用不依赖 sklearn 的假模型验证 GA / ACO / SA / PSO。"""

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from iceengine.public import (  # noqa: E402
    PredictorModel,
    SearchableModel,
    check_search_space,
    validate,
)

from _harness import check, expect_raises, get_registry, run_cases  # noqa: E402


class LinearModel(SearchableModel):
    """y = a*x + b；最优参数 a=3、b=2。"""

    def __init__(self, params=None):
        self.params = dict(params or {"a": 1.0, "b": 0})

    def search_space(self, context=None):
        return {
            "a": {"kind": "float", "low": 0.5, "high": 4.5, "title": "斜率"},
            "b": {"kind": "int", "low": 0, "high": 10, "title": "截距"},
        }

    def get_params(self):
        return dict(self.params)

    def with_params(self, **params):
        return LinearModel({**self.params, **params})

    def fit(self, x, y):
        return LinearModel(self.params)

    def predict(self, x):
        return self.params["a"] * np.asarray(x)[:, 0] + self.params["b"]


class PlainModel(PredictorModel):
    def predict(self, x):
        return np.zeros(len(x))


class EmptySpaceModel(LinearModel):
    def search_space(self, context=None):
        return {}


class ExplodingModel(LinearModel):
    """with_params 一定失败：用来验证"全失败"时要把原因带出来。"""

    def with_params(self, **params):
        raise RuntimeError("参数组合不可训练")


def _data():
    x = np.linspace(0.0, 1.0, 40).reshape(-1, 1)
    y = (3.0 * x[:, 0] + 2.0).reshape(-1, 1)
    return x, y


def _component(name, config):
    entry = get_registry().get_component("search", name)
    check(entry is not None, f"注册表里应有 search.{name}")
    return entry.cls(config)


def _run(name, config):
    x, y = _data()
    component = _component(name, config)
    return component.invoke(
        model=LinearModel(),
        x_train=x,
        y_train=y,
        x_valid=x,
        y_valid=y,
    )


def _assert_result(result, minimum, label):
    check(set(result) == {"model", "best_params", "history", "best_score"}, f"{label} 输出字段不对：{result.keys()}")
    check(result["best_score"] > minimum, f"{label} 最优分数应 > {minimum}，实际 {result['best_score']}")
    check(isinstance(result["model"], SearchableModel), f"{label} 应输出 SearchableModel")
    params = result["best_params"]
    check(list(params.columns) == ["param", "value"], f"{label} 参数表列不对：{list(params.columns)}")
    check(len(params) > 0, f"{label} 参数表不能为空")
    history = result["history"]
    check(
        list(history.columns) == ["iteration", "best", "mean", "worst"],
        f"{label} 历史表列不对：{list(history.columns)}",
    )
    check(len(history) >= 1, f"{label} 至少应有一代历史")
    return result


def case_genetic_search():
    result = _run(
        "GeneticSearch",
        {
            "population": 10,
            "generations": 10,
            "crossover_rate": 0.8,
            "mutation_rate": 0.3,
            "mutation_scale": 0.3,
            "elite": 1,
            "metric": "r2",
            "seed": 7,
            "max_seconds": 0,
        },
    )
    _assert_result(result, 0.9, "GA")


def case_genetic_search_repeatable():
    config = {
        "population": 8,
        "generations": 5,
        "crossover_rate": 0.8,
        "mutation_rate": 0.2,
        "mutation_scale": 0.2,
        "elite": 1,
        "metric": "r2",
        "seed": 11,
        "max_seconds": 0,
    }
    first = _run("GeneticSearch", config)
    second = _run("GeneticSearch", config)
    check(
        first["best_score"] == second["best_score"],
        f"同一 seed 的 GA 结果应一致：{first['best_score']} vs {second['best_score']}",
    )
    check(
        first["best_params"].equals(second["best_params"]),
        "同一 seed 的 GA 最优参数应一致",
    )


def case_ant_colony_search():
    result = _run(
        "AntColonySearch",
        {
            "ants": 10,
            "iterations": 10,
            "bins": 10,
            "evaporation": 0.5,
            "pheromone_weight": 1.0,
            "deposit": 1.0,
            "metric": "r2",
            "seed": 5,
            "max_seconds": 0,
        },
    )
    _assert_result(result, 0.8, "ACO")


def case_simulated_annealing():
    result = _run(
        "SimulatedAnnealing",
        {
            "iterations": 120,
            "initial_temp": 0.1,
            "cooling": 0.99,
            "step": 0.3,
            "metric": "r2",
            "seed": 3,
            "max_seconds": 0,
        },
    )
    _assert_result(result, 0.8, "SA")


def case_particle_swarm():
    result = _run(
        "ParticleSwarmOptimization",
        {
            "swarm": 10,
            "iterations": 10,
            "inertia": 0.7,
            "cognitive": 1.5,
            "social": 1.5,
            "velocity": 0.2,
            "metric": "r2",
            "seed": 9,
            "max_seconds": 0,
        },
    )
    _assert_result(result, 0.8, "PSO")


def case_unsupported_model():
    x, y = _data()
    component = _component(
        "GeneticSearch",
        {
            "population": 4,
            "generations": 2,
            "crossover_rate": 0.8,
            "mutation_rate": 0.2,
            "mutation_scale": 0.2,
            "elite": 1,
            "metric": "r2",
            "seed": 1,
            "max_seconds": 0,
        },
    )
    expect_raises(
        ValueError,
        lambda: component.invoke(
            model=PlainModel(),
            x_train=x,
            y_train=y,
            x_valid=x,
            y_valid=y,
        ),
        "SearchableModel",
    )


def case_empty_space_rejected():
    x, y = _data()
    component = _component(
        "GeneticSearch",
        {
            "population": 4,
            "generations": 2,
            "crossover_rate": 0.8,
            "mutation_rate": 0.2,
            "mutation_scale": 0.2,
            "elite": 1,
            "metric": "r2",
            "seed": 1,
            "max_seconds": 0,
        },
    )
    expect_raises(
        ValueError,
        lambda: component.invoke(
            model=EmptySpaceModel(),
            x_train=x,
            y_train=y,
            x_valid=x,
            y_valid=y,
        ),
        "参数空间为空",
    )


def case_all_failures_report_reason():
    """所有候选都失败时，错误里要带真实原因，不能只剩一个次数。"""
    x, y = _data()
    component = _component(
        "GeneticSearch",
        {
            "population": 4,
            "generations": 2,
            "crossover_rate": 0.8,
            "mutation_rate": 0.2,
            "mutation_scale": 0.2,
            "elite": 1,
            "metric": "r2",
            "seed": 1,
            "max_seconds": 0,
        },
    )
    expect_raises(
        ValueError,
        lambda: component.invoke(
            model=ExplodingModel(),
            x_train=x,
            y_train=y,
            x_valid=x,
            y_valid=y,
        ),
        "所有候选参数都训练失败",
        "RuntimeError",
        "参数组合不可训练",
    )


def case_check_search_space():
    good = check_search_space(
        {
            "a": {"kind": "float", "low": 0.1, "high": 10, "log": True},
            "b": {"kind": "int", "low": 0, "high": 5},
            "c": {"kind": "choice", "values": [None, "x", 1.0, True]},
        }
    )
    check(good["a"]["log"] is True and good["b"]["high"] == 5, f"正常空间应保留：{good}")
    check(check_search_space({}, allow_empty=True) == {}, "allow_empty 时空空间应放行")
    expect_raises(ValueError, lambda: check_search_space({}), "参数空间为空")
    for bad in (
        {"a": {"kind": "float", "low": 10, "high": 1}},
        {"a": {"kind": "int", "low": 0.5, "high": 2}},
        {"a": {"kind": "float", "low": 0, "high": 1, "log": True}},
        {"a": {"kind": "choice", "values": []}},
        {"a": {"kind": "choice", "values": [1, 1]}},
        {"a": {"kind": "nope", "low": 0, "high": 1}},
        {"a": {"kind": "int", "low": 0, "high": 1, "extra": 1}},
        {"a": "not a dict"},
    ):
        expect_raises(ValueError, lambda item=bad: check_search_space(item))


def case_search_real_ml_model():
    """search 插件只认 SearchableModel，真实 ml.Ridge 也应直接可搜。"""
    from _harness import invoke

    x, y = _data()
    model = invoke(get_registry(), "ml", "Ridge", {})["model"]
    component = _component(
        "GeneticSearch",
        {
            "population": 6,
            "generations": 5,
            "crossover_rate": 0.8,
            "mutation_rate": 0.3,
            "mutation_scale": 0.3,
            "elite": 1,
            "metric": "r2",
            "seed": 13,
            "max_seconds": 0,
        },
    )
    result = component.invoke(
        model=model,
        x_train=x,
        y_train=y,
        x_valid=x,
        y_valid=y,
    )
    _assert_result(result, 0.9, "GA+Ridge")


def case_search_workflow_validates():
    """search 节点与 SplitTable / ml.Ridge / SaveModel 的端口类型必须能通过校验。"""
    raw = {
        "name": "search-demo",
        "nodes": [
            {
                "id": "n1",
                "plugin": "dataio",
                "component": "LoadCSV",
                "config": {"path": "${workspace}/data.csv"},
                "inputs": {},
            },
            {
                "id": "n2",
                "plugin": "dataset",
                "component": "SplitXY",
                "config": {"feature": ["x"], "target": "y"},
                "inputs": {"data": {"from": "n1", "port": "table"}},
            },
            {
                "id": "n3",
                "plugin": "dataset",
                "component": "SplitTable",
                "config": {"test_size": 0.2, "seed": 42},
                "inputs": {
                    "x": {"from": "n2", "port": "x"},
                    "y": {"from": "n2", "port": "y"},
                },
            },
            {
                "id": "n4",
                "plugin": "ml",
                "component": "Ridge",
                "config": {},
                "inputs": {},
            },
            {
                "id": "n5",
                "plugin": "search",
                "component": "GeneticSearch",
                "config": {"population": 4, "generations": 2},
                "inputs": {
                    "model": {"from": "n4", "port": "model"},
                    "x_train": {"from": "n3", "port": "x_train"},
                    "y_train": {"from": "n3", "port": "y_train"},
                    "x_valid": {"from": "n3", "port": "x_test"},
                    "y_valid": {"from": "n3", "port": "y_test"},
                },
            },
            {
                "id": "n6",
                "plugin": "ml",
                "component": "SaveModel",
                "config": {"path": "${workspace}/best.joblib"},
                "inputs": {"model": {"from": "n5", "port": "model"}},
            },
            {
                "id": "n7",
                "plugin": "ml",
                "component": "TrainModel",
                "config": {},
                "inputs": {
                    "model": {"from": "n4", "port": "model"},
                    "x": {"from": "n3", "port": "x_train"},
                    "y": {"from": "n3", "port": "y_train"},
                },
            },
        ],
    }
    report = validate(get_registry(), raw)
    check(report.ok, f"search 工作流应校验通过：{report.errors}")
    check(
        report.workflow.order == ["n1", "n4", "n2", "n3", "n5", "n7", "n6"],
        f"执行顺序不对：{report.workflow.order}",
    )


CASES = [
    ("遗传算法能搜到已知最优", case_genetic_search),
    ("遗传算法同 seed 可复现", case_genetic_search_repeatable),
    ("蚁群算法能搜索参数", case_ant_colony_search),
    ("模拟退火能搜索参数", case_simulated_annealing),
    ("粒子群能搜索参数", case_particle_swarm),
    ("search 插件可直接搜索 ml.Ridge", case_search_real_ml_model),
    ("search 工作流端口类型可校验", case_search_workflow_validates),
    ("不支持的模型明确报错", case_unsupported_model),
    ("空参数空间明确报错", case_empty_space_rejected),
    ("所有候选失败时带上真实原因", case_all_failures_report_reason),
    ("参数空间校验规则", case_check_search_space),
]


def main():
    return run_cases("search", CASES)


if __name__ == "__main__":
    sys.exit(main())
