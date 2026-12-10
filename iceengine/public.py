"""引擎对外公共接口。

外部代码（Studio、Platform、官方 hooks、插件，以及第三方项目）**只允许**从这里
import。``iceengine`` 下的其他模块（loader / registry / runner / ...）都是内部实现，
随时可能调整；``tests/test_boundaries.py`` 会强制这条边界。

插件作者常用的 ``Component`` / ``PredictorModel`` / ``expand_env`` / ``check_array``，
宿主常用的 ``Registry`` / ``run`` / ``prepare`` / ``run_once`` / ``serialize``，都从这里导出。
"""

from .api import (
    Component,
    PredictorModel,
    SearchableModel,
    TrainableModel,
    check_search_space,
    expand_env,
)
from .env import new_run_id, parse_pairs
from .errors import (
    ExecutionError,
    HookError,
    MissingInput,
    PluginLoadError,
    PluginNameConflict,
    RunAborted,
    SchemaError,
    TypeIdError,
    ValidationFailed,
    WorkflowError,
)
from .loader import DEFAULT_DIR, name_conflict_message, scan_plugin_root
from .preview import detail, preview
from .registry import ComponentEntry, Registry
from .runner import Execution, NodeResult, execute, prepare, run, run_once
from .serialize import serialize
from .stdtypes import check_array
from .typeid import qualify, resolve
from .workflow import Workflow, load_workflow, validate

__all__ = [
    # 插件 SDK
    "Component",
    "PredictorModel",
    "TrainableModel",
    "SearchableModel",
    "check_search_space",
    "expand_env",
    "check_array",
    # 宿主 / 嵌入式执行
    "Registry",
    "ComponentEntry",
    "Execution",
    "NodeResult",
    "prepare",
    "run_once",
    "execute",
    "run",
    "serialize",
    # 校验与工作流
    "Workflow",
    "load_workflow",
    "validate",
    # 展示与环境
    "preview",
    "detail",
    "parse_pairs",
    "new_run_id",
    # 类型
    "qualify",
    "resolve",
    # 插件目录
    "DEFAULT_DIR",
    "scan_plugin_root",
    "name_conflict_message",
    # 异常
    "WorkflowError",
    "PluginLoadError",
    "PluginNameConflict",
    "SchemaError",
    "TypeIdError",
    "HookError",
    "ValidationFailed",
    "RunAborted",
    "ExecutionError",
    "MissingInput",
]
