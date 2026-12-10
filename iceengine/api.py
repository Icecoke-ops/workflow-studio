"""插件与引擎之间的接口约定。

每个组件类必须：

* 继承 :class:`Component`
* 提供 ``name`` / ``title`` / ``desc``
* 实现三个静态方法：``config_schema()`` / ``input_schema()`` / ``output_schema()``
* 实现 ``__init__(self, config)`` 与 ``invoke(self, **inputs)``
* 可选实现 ``close()``
"""

import math
import os
import re
from abc import ABC, abstractmethod

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

SEARCH_KINDS = ("int", "float", "choice")
_SEARCH_KEYS = {
    "int": {"kind", "low", "high", "title"},
    "float": {"kind", "low", "high", "log", "title"},
    "choice": {"kind", "values", "title"},
}


def _is_number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def check_search_space(space, *, allow_empty=False):
    """校验并规范化 ``SearchableModel.search_space()`` 的返回值。

    参数空间是一个 ``{参数名: 描述}`` 的 dict；只允许 ``int`` / ``float`` / ``choice``
    三种描述。返回深拷贝后的规范化结果（方便 GA/ACO 等直接消费）。
    """

    if not isinstance(space, dict):
        raise ValueError(f"参数空间必须是 dict，实际 {type(space).__name__}")
    if not space:
        if allow_empty:
            return {}
        raise ValueError("参数空间为空：该模型没有可搜索的参数")

    checked = {}
    for name, spec in space.items():
        if not isinstance(name, str) or not name.isidentifier():
            raise ValueError(f"参数空间里的参数名不合法：{name!r}")
        if not isinstance(spec, dict):
            raise ValueError(f"{name}: 参数描述必须是 dict")
        kind = spec.get("kind")
        if kind not in SEARCH_KINDS:
            raise ValueError(f"{name}: kind 必须是 {SEARCH_KINDS} 之一，实际 {kind!r}")
        extra = set(spec) - _SEARCH_KEYS[kind]
        if extra:
            raise ValueError(f"{name}: 参数描述里有不支持的字段 {sorted(extra)}")
        item = {"kind": kind}
        if "title" in spec:
            if not isinstance(spec["title"], str):
                raise ValueError(f"{name}: title 必须是字符串")
            item["title"] = spec["title"]

        if kind in ("int", "float"):
            low, high = spec.get("low"), spec.get("high")
            if kind == "int":
                if not isinstance(low, int) or isinstance(low, bool):
                    raise ValueError(f"{name}: int 的 low 必须是整数")
                if not isinstance(high, int) or isinstance(high, bool):
                    raise ValueError(f"{name}: int 的 high 必须是整数")
            else:
                if not _is_number(low) or not _is_number(high):
                    raise ValueError(f"{name}: float 的 low/high 必须是有限数值")
            if low > high:
                raise ValueError(f"{name}: low 不能大于 high（{low} > {high}）")
            item.update(low=low, high=high)
            if kind == "float" and spec.get("log"):
                if low <= 0:
                    raise ValueError(f"{name}: log 采样要求 low > 0")
                item["log"] = True
        else:
            values = spec.get("values")
            if not isinstance(values, (list, tuple)) or not values:
                raise ValueError(f"{name}: choice 的 values 必须是非空列表")
            seen = set()
            clean = []
            for value in values:
                if value is not None and not isinstance(value, (str, int, float, bool)):
                    raise ValueError(f"{name}: choice 的值只能是字符串/数字/布尔/null")
                if isinstance(value, float) and not math.isfinite(value):
                    raise ValueError(f"{name}: choice 的值不能是 NaN/Inf")
                key = (type(value).__name__, repr(value))
                if key in seen:
                    raise ValueError(f"{name}: choice 的值重复：{value!r}")
                seen.add(key)
                clean.append(value)
            item["values"] = clean
        checked[name] = item
    return checked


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


class TrainableModel(PredictorModel):
    """可训练模型的规格：本身是模型，但需要先 ``fit`` 才能用于预测。

    ``fit`` 必须是**纯的**：不能修改 ``self``，要返回训练好的模型对象；
    这样同一个模型规格可以被多个 Train 节点/并行分支复用。
    """

    @abstractmethod
    def fit(self, x, y) -> "PredictorModel":
        """在 x/y 上训练，返回训练好的模型；不修改 self。"""


class SearchableModel(TrainableModel):
    """可被参数搜索算法调优的模型规格。

    ``with_params`` 不传参数就是复制；传参数就是复制并覆盖指定超参数。
    原模型规格永远不被修改。
    """

    @abstractmethod
    def with_params(self, **params) -> "SearchableModel":
        """复制一份未训练规格并覆盖参数；``with_params()`` 等价于复制。"""

    @abstractmethod
    def get_params(self) -> dict:
        """返回当前基础参数（不含训练状态）。"""

    @abstractmethod
    def search_space(self, context=None) -> dict:
        """返回参数空间；``context`` 可选，含 ``n_features`` / ``n_samples``。"""
