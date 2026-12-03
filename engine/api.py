"""插件与引擎之间的接口约定。

每个组件类必须：

* 继承 :class:`Component`
* 提供 ``name`` / ``title`` / ``desc``
* 实现三个静态方法：``config_schema()`` / ``input_schema()`` / ``output_schema()``
* 实现 ``__init__(self, config)`` 与 ``invoke(self, **inputs)``
* 可选实现 ``close()``
"""

import os
import re
from abc import ABC, abstractmethod

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env(text):
    """展开 ``${NAME}``；NAME 未定义时抛 ValueError 并指出名字。"""
    if not isinstance(text, str):
        return text

    def substitute(match):
        name = match.group(1)
        if name not in os.environ:
            raise ValueError(f"环境变量未定义：{name}")
        return os.environ[name]

    return _ENV_REF.sub(substitute, text)


class Component(ABC):
    """所有插件组件必须实现的接口。

    同一个实例可能被多次 ``invoke``（平台 prepare 一次、反复执行同一张图）：
    ``__init__`` 只调用一次，``invoke`` 可能调用多次，实现必须自行保证可重入、
    不在实例上留下跨次残留状态。
    """

    name: str = ""
    title: str = ""
    desc: str = ""

    @staticmethod
    @abstractmethod
    def config_schema() -> dict:
        """返回初始化参数 schema。"""

    @staticmethod
    @abstractmethod
    def input_schema() -> dict:
        """返回输入端口 schema。"""

    @staticmethod
    @abstractmethod
    def output_schema() -> dict:
        """返回输出端口 schema。"""

    @abstractmethod
    def __init__(self, config: dict) -> None:
        """节点初始化。config 已按 schema 校验并补齐默认值。"""

    @abstractmethod
    def invoke(self, **inputs):
        """执行节点，返回 {输出端口名: 值}。"""

    def close(self) -> None:
        """可选：释放资源，引擎在流程结束后调用。"""


class PredictorModel(ABC):
    """标准模型契约：``std_1.0@model`` 的载体必须继承它。

    两道强制：

    * 继承但没实现 ``predict`` → 构造模型时就抛 ``TypeError``（产出方节点里）
    * 没继承 → 引擎的输出类型校验拦住，报在产出方节点和端口上
    """

    @abstractmethod
    def predict(self, x):
        """输入二维 numpy 数组（``std_1.0@array``），返回与行数等长的预测值。"""
