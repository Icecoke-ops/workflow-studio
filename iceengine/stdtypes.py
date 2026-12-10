"""引擎内置的标准类型（相当于 java.util）与它们绑定的抽象基类。

标准类型**不依赖任何插件**，永远可用。插件可以定义自己的类型给别家引用，
但只有引擎能定义「被继承的契约」——否则每个插件都自称标准，生态就散了。

类型标识：``std_1.0@table``、``std_1.0@model`` ……
"""

import sys

from .api import PredictorModel

PLUGIN_NAME = "std"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "标准类型"

TYPES = {
    "table": "表格数据（pandas.DataFrame）",
    "array": "数组",
    "number": "数值（int 或 float）",
    "string": "字符串",
    "boolean": "布尔值",
    "model": "预测模型，载体必须继承 PredictorModel 并实现 predict(x)，输入二维 numpy 数组（std_1.0@array）",
}

# 类型 -> 必须继承的抽象基类。只有引擎能声明，插件不行。
MODELS = {
    "model": PredictorModel,
}


def type_id(short):
    return f"{PLUGIN_NAME}_{PLUGIN_VERSION}@{short}"


def check_array(value):
    """校验 ``std_1.0@array`` 的载体，合法返回原值，不合法抛 ValueError。

    约束：二维 numpy 数组，dtype 为数值或布尔；0 行 / 0 列仍算合法（只是没有数据）。
    不 import numpy：没装 numpy 时引擎照常加载，此时任何值都进不了 ndarray 分支。
    """
    name = type_id("array")
    np = sys.modules.get("numpy")
    if np is None or not isinstance(value, np.ndarray):
        raise ValueError(f"{name} 需要 numpy.ndarray，实际是 {type(value).__name__}")
    if value.ndim != 2:
        raise ValueError(f"{name} 需要二维 numpy 数组，当前是 {value.ndim} 维")
    # dtype.kind：b 布尔、i/u 整数、f 浮点；复数与 object/字符串不算数值。
    if value.dtype.kind not in "biuf":
        raise ValueError(f"{name} 的 dtype 只允许数值与布尔，当前是 {value.dtype}")
    return value
