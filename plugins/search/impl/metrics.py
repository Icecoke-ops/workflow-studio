"""回归评分：统一“越大越好”。"""

import math

import numpy as np


def score(metric, y_true, y_pred):
    truth = np.asarray(y_true, dtype=float).reshape(-1)
    pred = np.asarray(y_pred, dtype=float).reshape(-1)
    if truth.shape[0] != pred.shape[0]:
        raise ValueError(f"验证集行数不一致：y {truth.shape[0]} 行，预测 {pred.shape[0]} 行")
    if truth.shape[0] == 0:
        return -math.inf

    residual = truth - pred
    if metric == "r2":
        ss_res = float(np.sum(residual * residual))
        ss_tot = float(np.sum((truth - truth.mean()) ** 2))
        if ss_tot == 0.0:
            return 1.0 if ss_res == 0.0 else 0.0
        return 1.0 - ss_res / ss_tot
    if metric == "neg_rmse":
        return -math.sqrt(float(np.mean(residual * residual)))
    if metric == "neg_mae":
        return -float(np.mean(np.abs(residual)))
    if metric == "mape":
        mask = truth != 0
        if not np.any(mask):
            return -math.inf
        return -float(np.mean(np.abs(residual[mask] / truth[mask])))
    raise ValueError(f"未知评分指标：{metric!r}")
