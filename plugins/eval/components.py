"""eval 插件声明：回归指标评估。"""

from eval.impl.evaluate import EvaluateRegression

PLUGIN_NAME = "eval"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "评估"
COMPONENTS = [EvaluateRegression]
