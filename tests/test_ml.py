"""ml 插件组件行为测试：5 个回归模型、PredictModel 与模型持久化。

EvaluateRegression 在 eval 插件，用例见 tests/test_eval.py。
直接运行：python tests/test_ml.py
"""

import io
import json
import os
import pickle
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from iceengine import __version__ as ENGINE_VERSION
from iceengine.public import PredictorModel, SearchableModel, check_search_space
from iceengine.registry import Registry

from _harness import (
    check,
    env_guard,
    expect_raises,
    get_registry,
    invoke,
    run_cases,
)


def training_frame():
    rng = np.random.default_rng(7)
    x1 = rng.uniform(0.0, 10.0, 80)
    x2 = rng.uniform(0.0, 5.0, 80)
    y = 2.0 * x1 - 3.0 * x2 + 1.0 + rng.normal(0.0, 0.1, 80)
    return pd.DataFrame({"x1": x1, "x2": x2, "y": y})


def training_arrays():
    frame = training_frame()
    return frame[["x1", "x2"]].to_numpy(), frame[["y"]].to_numpy()


def model_spec(component, config=None, registry=None):
    return invoke(registry or get_registry(), "ml", component, config or {})["model"]


def train(component, config=None, registry=None):
    spec = model_spec(component, config, registry)
    x, y = training_arrays()
    return invoke(
        registry or get_registry(), "ml", "TrainModel", {}, model=spec, x=x, y=y
    )["model"]


def assert_predicts(component, config=None):
    model = train(component, config)
    check(
        isinstance(model, PredictorModel),
        f"{component} 的输出必须继承 PredictorModel，实际 {type(model).__name__}",
    )
    x, _ = training_arrays()
    predictions = model.predict(x)
    check(len(predictions) == len(x), f"{component} 预测行数不对")
    return model


def case_linear_regression():
    assert_predicts("LinearRegression")


def case_ridge():
    assert_predicts("Ridge")


def case_lasso():
    assert_predicts("Lasso")


def case_random_forest():
    assert_predicts("RandomForestRegressor", {"n_estimators": 20, "random_state": 0})


def case_gradient_boosting():
    assert_predicts(
        "GradientBoostingRegressor", {"n_estimators": 20, "max_depth": 2}
    )


def _safe_value(spec):
    if spec["kind"] == "int":
        return spec["low"]
    if spec["kind"] == "float":
        return spec["low"]
    return spec["values"][-1]


class _PlainPredictor(PredictorModel):
    def predict(self, x):
        return np.zeros(len(x))


def case_train_model_rejects_plain_model():
    x, y = training_arrays()
    expect_raises(
        ValueError,
        lambda: invoke(
            get_registry(),
            "ml",
            "TrainModel",
            {},
            model=_PlainPredictor(),
            x=x,
            y=y,
        ),
        "不支持训练",
    )


def case_searchable_models():
    """可搜参模型要能返回合法参数空间，clone/fit 后还能预测。"""
    configs = {
        "Ridge": {},
        "Lasso": {},
        "RandomForestRegressor": {"n_estimators": 20, "random_state": 0},
        "GradientBoostingRegressor": {"n_estimators": 20, "max_depth": 2},
    }
    x, y = training_arrays()
    for name, config in configs.items():
        spec = model_spec(name, config)
        check(isinstance(spec, SearchableModel), f"{name} 应实现 SearchableModel")
        space = check_search_space(spec.search_space())
        check(space, f"{name} 的参数空间不能为空")
        overrides = {key: _safe_value(item) for key, item in space.items()}
        candidate = spec.with_params(**overrides)
        check(isinstance(candidate, SearchableModel), f"{name}.with_params 应返回 SearchableModel")
        check(candidate is not spec, f"{name}.with_params 必须返回新对象")
        params = candidate.get_params()
        for key, value in overrides.items():
            check(params.get(key) == value, f"{name}.with_params 未写入参数 {key}={value!r}")
        trained = candidate.fit(x, y)
        check(trained is not candidate, f"{name}.fit 必须返回新对象（纯 fit）")
        check(
            getattr(candidate, "estimator", None) is None,
            f"{name}.fit 不能原地训练规格",
        )
        predictions = trained.predict(x)
        check(len(predictions) == len(x), f"{name} fit 后预测行数不对")

    linear = model_spec("LinearRegression")
    check(isinstance(linear, SearchableModel), "LinearRegression 也应实现 SearchableModel")
    check(
        check_search_space(linear.search_space(), allow_empty=True) == {},
        "LinearRegression 没有可搜参数，空间应为空",
    )


# --------------------------------------------------------------------------
# PredictModel
# --------------------------------------------------------------------------

def case_predict_model_outputs_array():
    """PredictModel 入 x 数组、出 predictions 数组（n 行 1 列）。"""
    model = train("LinearRegression", registry=persistence_registry())
    x, _ = training_arrays()
    predictions = invoke(
        persistence_registry(), "ml", "PredictModel", {}, model=model, x=x
    )["predictions"]
    check(isinstance(predictions, np.ndarray), f"必须是 ndarray：{type(predictions).__name__}")
    check(predictions.shape == (len(x), 1), f"形状应为 (n, 1)：{predictions.shape}")
    check(
        np.allclose(predictions[:, 0], model.predict(x)),
        "PredictModel 输出应与模型直接预测一致",
    )


# --------------------------------------------------------------------------
# SaveModel / LoadModel
# --------------------------------------------------------------------------

_PERSIST_REGISTRY = None


def persistence_registry():
    """持久化用例必须用「当前 sys.modules 里的组件类」，不能用 _harness 的缓存。

    test_runner 里会重新 load 一次真实插件（purge + 重新 import），那之后缓存
    registry 里的模型类已经和 sys.modules 里的对不上，pickle 按名字反查类时会炸
    （Can't pickle ...: it's not the same object as ...）。这里重新 load 一次，
    让类对象和模块对象重新对齐。
    """
    global _PERSIST_REGISTRY
    if _PERSIST_REGISTRY is None:
        _PERSIST_REGISTRY = Registry().load(ROOT / "plugins")
    return _PERSIST_REGISTRY


def _predictions(model, x=None):
    data = training_arrays()[0] if x is None else x
    return invoke(
        persistence_registry(), "ml", "PredictModel", {}, model=model, x=data
    )["predictions"]


def _save_model(model, path):
    return invoke(
        persistence_registry(), "ml", "SaveModel", {"path": path}, model=model
    )["model"]


def _load_model(path):
    return invoke(persistence_registry(), "ml", "LoadModel", {"path": path})["model"]


def case_save_load_roundtrip():
    """训练 → 存盘 → 同进程读回：预测值必须与内存模型逐位一致。"""
    model = train("LinearRegression", registry=persistence_registry())
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_") as tmp:
        path = Path(tmp) / "model.pkl"
        _save_model(model, str(path))
        check(path.is_file(), f"SaveModel 应写出文件：{path}")
        loaded = _load_model(str(path))
        memory_pred = _predictions(model)
        file_pred = _predictions(loaded)
    check(isinstance(loaded, PredictorModel), "读回的模型应仍是 PredictorModel")
    check(
        np.array_equal(memory_pred, file_pred),
        "读回的模型预测值与内存模型不一致",
    )


def case_save_load_cross_process():
    """新起一个 iceengine run 进程加载同一模型文件，指标表仍逐字节一致。"""
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_process_") as tmp:
        root = Path(tmp)
        model = train("LinearRegression", registry=persistence_registry())
        model_path = root / "model.pkl"
        _save_model(model, str(model_path))

        features_path = root / "features.csv"
        training_frame().head(20).to_csv(features_path, index=False)
        # 父进程也用 LoadCSV 读同一份特征：pandas 的 CSV 解析有 1 ulp 误差，
        # 直接拿内存里的原始浮点比会误判，必须让两边喂给模型的是同一批 double。
        loaded = invoke(
            get_registry(), "dataio", "LoadCSV", {"path": str(features_path)}
        )["table"]
        x = loaded[["x1", "x2"]].to_numpy()
        y = loaded[["y"]].to_numpy()
        metrics = invoke(
            get_registry(),
            "eval",
            "EvaluateRegression",
            {},
            y_true=y,
            y_pred=_predictions(model, x),
        )["metrics"]
        parent_csv = root / "parent.csv"
        invoke(
            get_registry(),
            "dataio",
            "SaveCSV",
            {"path": str(parent_csv)},
            data=metrics,
        )

        workflow = {
            "name": "persist-cross-process",
            "nodes": [
                {
                    "id": "n1",
                    "plugin": "dataio",
                    "component": "LoadCSV",
                    "config": {"path": str(features_path)},
                    "inputs": {},
                },
                {
                    "id": "n2",
                    "plugin": "dataset",
                    "component": "SplitXY",
                    "config": {"feature": ["x1", "x2"], "target": "y"},
                    "inputs": {"data": {"from": "n1", "port": "table"}},
                },
                {
                    "id": "n3",
                    "plugin": "ml",
                    "component": "LoadModel",
                    "config": {"path": str(model_path)},
                    "inputs": {},
                },
                {
                    "id": "n4",
                    "plugin": "ml",
                    "component": "PredictModel",
                    "config": {},
                    "inputs": {
                        "model": {"from": "n3", "port": "model"},
                        "x": {"from": "n2", "port": "x"},
                    },
                },
                {
                    "id": "n5",
                    "plugin": "eval",
                    "component": "EvaluateRegression",
                    "config": {},
                    "inputs": {
                        "y_true": {"from": "n2", "port": "y"},
                        "y_pred": {"from": "n4", "port": "predictions"},
                    },
                },
                {
                    "id": "n6",
                    "plugin": "dataio",
                    "component": "SaveCSV",
                    "config": {"path": str(root / "child.csv")},
                    "inputs": {"data": {"from": "n5", "port": "metrics"}},
                },
            ],
        }
        workflow_path = root / "run.json"
        workflow_path.write_text(
            json.dumps(workflow, ensure_ascii=False), encoding="utf-8"
        )

        log_path = root / "child.log"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        env["PYTHONIOENCODING"] = "utf-8"
        with open(log_path, "wb") as handle:
            completed = subprocess.run(
                [sys.executable, "-m", "iceengine", "run", str(workflow_path)],
                cwd=tmp,
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
            )
        check(
            completed.returncode == 0,
            f"新进程执行失败：{log_path.read_text(encoding='utf-8', errors='replace')}",
        )

        child_csv = root / "child.csv"
        check(child_csv.is_file(), "子进程应写出指标 CSV")
        check(
            child_csv.read_bytes() == parent_csv.read_bytes(),
            "跨进程加载模型后的指标与父进程不一致",
        )


def case_save_load_workspace_expansion():
    with env_guard(), tempfile.TemporaryDirectory(prefix="engine_ml_model_env_") as tmp:
        os.environ["workspace"] = tmp
        model = train("LinearRegression", registry=persistence_registry())
        _save_model(model, "${workspace}/model.pkl")
        target = Path(tmp) / "model.pkl"
        check(target.is_file(), f"${{workspace}} 应展开到临时目录：{target}")
        loaded = _load_model("${workspace}/model.pkl")
        check(
            np.array_equal(_predictions(model), _predictions(loaded)),
            "经 ${workspace} 读回的模型预测不一致",
        )


def case_load_model_not_model_file():
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_bad_") as tmp:
        path = Path(tmp) / "note.json"
        path.write_text('{"hello": 1}', encoding="utf-8")
        expect_raises(ValueError, lambda: _load_model(str(path)), "不是模型文件")


def case_load_model_wrong_magic():
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_magic_") as tmp:
        path = Path(tmp) / "bad.pkl"
        with open(path, "wb") as handle:
            pickle.dump({"magic": "not-a-model", "model": None}, handle)
        expect_raises(ValueError, lambda: _load_model(str(path)), "不是模型文件")


def case_load_model_missing_file():
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_missing_") as tmp:
        path = Path(tmp) / "nope.pkl"
        expect_raises(
            ValueError, lambda: _load_model(str(path)), "模型文件不存在", str(path)
        )


def case_save_model_creates_missing_parent_dir():
    """父目录不存在时自建：保存成功、目录出现、LoadModel 能读回且预测一致。"""
    model = train("LinearRegression", registry=persistence_registry())
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_dir_") as tmp:
        target = Path(tmp) / "no_such_dir" / "sub" / "model.pkl"
        check(not target.parent.exists(), f"前置条件：父目录不应存在：{target.parent}")
        _save_model(model, str(target))
        check(target.is_file(), f"SaveModel 应写出文件：{target}")
        check(target.parent.is_dir(), f"SaveModel 应自动创建父目录：{target.parent}")
        loaded = _load_model(str(target))
        check(
            np.array_equal(_predictions(model), _predictions(loaded)),
            "自动建目录保存后读回的模型预测不一致",
        )


def case_save_model_create_parent_fails():
    """中间段是文件时建目录失败：报「创建父目录失败」并带出错的那段路径。"""
    model = train("LinearRegression", registry=persistence_registry())
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_blocked_") as tmp:
        blocker = Path(tmp) / "blocker"
        blocker.write_text("not a dir", encoding="utf-8")
        target = blocker / "sub" / "model.pkl"
        exc = expect_raises(
            ValueError,
            lambda: _save_model(model, str(target)),
            "创建父目录失败",
            str(target.parent),
            str(blocker),
        )
    check(
        "写入模型失败" not in str(exc),
        f"建目录失败应报创建父目录，而不是写入失败：{exc}",
    )


def case_save_model_passthrough():
    """输出必须与输入是同一个模型对象，训练 → 保存 → 评估才能串起来。"""
    model = train("LinearRegression", registry=persistence_registry())
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_pass_") as tmp:
        returned = _save_model(model, str(Path(tmp) / "model.pkl"))
    check(returned is model, "SaveModel 应原样透传模型对象，而不是拷贝")


def _mutated_model_file(tmp, mutate):
    """用 SaveModel 正常存一份，再把存档读出来改字段写回，不碰产品代码。"""
    model = train("LinearRegression", registry=persistence_registry())
    path = Path(tmp) / "model.pkl"
    _save_model(model, str(path))
    payload = joblib.load(path)
    mutate(payload)
    joblib.dump(payload, path)
    return model, path


def case_load_model_engine_version_mismatch_warns():
    """引擎版本只警告：加载成功、stderr 有 [警告]，预测值逐位一致。"""
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_engine_") as tmp:
        model, path = _mutated_model_file(
            tmp, lambda payload: payload.update({"engine": "0.0.9"})
        )
        err = io.StringIO()
        with redirect_stderr(err):
            loaded = _load_model(str(path))
        text = err.getvalue()
        memory_pred = _predictions(model)
        file_pred = _predictions(loaded)
    check("[警告]" in text, f"引擎版本不符应有 [警告]：{text!r}")
    check("0.0.9" in text, f"警告应带存档里的引擎版本：{text!r}")
    check(ENGINE_VERSION in text, f"警告应带当前引擎版本：{text!r}")
    check(
        np.array_equal(memory_pred, file_pred),
        "引擎版本不符只是警告，预测结果必须与原始模型逐位一致",
    )


def case_load_model_plugin_version_mismatch():
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_pver_") as tmp:
        _, path = _mutated_model_file(
            tmp, lambda payload: payload.update({"plugin_version": "9.9"})
        )
        exc = expect_raises(
            ValueError, lambda: _load_model(str(path)), "ml v9.9", "ml v1.0"
        )
    check("插件版本" in str(exc), f"错误信息应说明插件版本不匹配：{exc}")


def case_load_model_class_mismatch():
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_cls_") as tmp:
        _, path = _mutated_model_file(
            tmp, lambda payload: payload.update({"class": "fake.module.FakeModel"})
        )
        exc = expect_raises(
            ValueError,
            lambda: _load_model(str(path)),
            "fake.module.FakeModel",
            "ml.impl.model.SklearnModel",
        )
    check("模型类不匹配" in str(exc), f"错误信息应说明类不匹配：{exc}")


def case_load_model_same_version_silent():
    """同版本加载不能顺带打警告：只有引擎版本不同才警告。"""
    with tempfile.TemporaryDirectory(prefix="engine_ml_model_quiet_") as tmp:
        model = train("LinearRegression", registry=persistence_registry())
        path = Path(tmp) / "model.pkl"
        _save_model(model, str(path))
        err = io.StringIO()
        with redirect_stderr(err):
            _load_model(str(path))
        text = err.getvalue()
    check(text == "", f"同版本加载不应有 stderr 输出：{text!r}")


CASES = [
    ("LinearRegression 训练并输出 PredictorModel", case_linear_regression),
    ("Ridge 训练并输出 PredictorModel", case_ridge),
    ("Lasso 训练并输出 PredictorModel", case_lasso),
    ("RandomForestRegressor 训练并输出 PredictorModel", case_random_forest),
    ("GradientBoostingRegressor 训练并输出 PredictorModel", case_gradient_boosting),
    ("可搜参模型：空间合法、with_params/fit 可预测", case_searchable_models),
    ("TrainModel 拒绝非可训练模型", case_train_model_rejects_plain_model),
    ("PredictModel 入 x 数组、出 predictions 数组", case_predict_model_outputs_array),
    ("SaveModel/LoadModel 同进程往返预测逐位一致", case_save_load_roundtrip),
    ("新进程加载保存的模型并复现指标", case_save_load_cross_process),
    ("SaveModel/LoadModel 支持 ${workspace} 展开", case_save_load_workspace_expansion),
    ("LoadModel 读非模型文件报「不是模型文件」", case_load_model_not_model_file),
    ("LoadModel magic 不符报「不是模型文件」", case_load_model_wrong_magic),
    ("LoadModel 文件不存在报路径", case_load_model_missing_file),
    ("SaveModel 父目录不存在时自建并读回一致", case_save_model_creates_missing_parent_dir),
    ("SaveModel 建目录失败报「创建父目录失败」并带路径", case_save_model_create_parent_fails),
    ("SaveModel 原样透传模型对象", case_save_model_passthrough),
    ("引擎版本不符只警告且预测逐位一致", case_load_model_engine_version_mismatch_warns),
    ("插件版本不符硬错并给两个版本号", case_load_model_plugin_version_mismatch),
    ("模型类路径不符硬错并给两个类名", case_load_model_class_mismatch),
    ("同版本加载 stderr 为空", case_load_model_same_version_silent),
]


def main():
    return run_cases("ml", CASES)


if __name__ == "__main__":
    sys.exit(main())
