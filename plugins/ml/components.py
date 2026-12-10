"""ml 插件声明：回归模型、通用预测与模型持久化。"""

from ml.impl.persist import LoadModel, SaveModel
from ml.impl.predict_model import PredictModel
from ml.impl.regressors import (
    GradientBoostingRegressor,
    Lasso,
    LinearRegression,
    RandomForestRegressor,
    Ridge,
)
from ml.impl.train import TrainModel

PLUGIN_NAME = "ml"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "机器学习回归"
COMPONENTS = [
    LinearRegression,
    Ridge,
    Lasso,
    RandomForestRegressor,
    GradientBoostingRegressor,
    PredictModel,
    SaveModel,
    LoadModel,
    TrainModel,
]
