"""平台 ``/api`` 路由清单：唯一的派发表，也是测试枚举路由的入口。

``server._api`` 用 :func:`match` 按这张表派发，所以“加了路由却忘了登记”不可能
发生；反过来，测试可以 ``from wfplatform.routes import API_ROUTES`` 逐条打一遍，
确认每个响应都过统一脱敏出口。

``{...}`` 是占位段：正好占一段路径、不能为空（``/api/graphs//runs`` 这种不匹配）。
"""

from typing import NamedTuple, Optional, Tuple


class ApiRoute(NamedTuple):
    """一条路由：方法 + 路径模板 + 处理函数名（``PlatformHandler`` 上的 ``_<action>``）。"""

    method: str
    pattern: str
    action: str


class Match(NamedTuple):
    """一次匹配的结果。

    ``action`` 是命中的处理函数名；``allowed`` 是这段路径支持的方法——
    ``action`` 为 ``None`` 而 ``allowed`` 非空表示“路径在、方法不支持”（405），
    ``allowed`` 为空表示“接口不存在”（404）。
    """

    action: Optional[str]
    params: dict
    allowed: Tuple[str, ...]


API_ROUTES = (
    ApiRoute("GET", "/api/graphs", "list_graphs"),
    ApiRoute("POST", "/api/graphs", "create_graph"),
    ApiRoute("GET", "/api/graphs/{graph_uuid}", "get_graph"),
    ApiRoute("DELETE", "/api/graphs/{graph_uuid}", "delete_graph"),
    ApiRoute("POST", "/api/graphs/{graph_uuid}/run", "run_graph"),
    ApiRoute("POST", "/api/graphs/{graph_uuid}/init", "init_graph"),
    ApiRoute("GET", "/api/graphs/{graph_uuid}/runs", "list_runs"),
    ApiRoute("DELETE", "/api/graphs/{graph_uuid}/runs", "clear_runs"),
    ApiRoute("GET", "/api/graphs/{graph_uuid}/runs/{run_id}", "get_run"),
    ApiRoute("GET", "/api/graphs/{graph_uuid}/flow", "get_flow"),
)

# 模板在 import 时切成段，请求来了只做长度 / 字面量比较。
_COMPILED = tuple((route, tuple(route.pattern.lstrip("/").split("/"))) for route in API_ROUTES)


def api_paths():
    """所有登记过的路径模板（去重、有序），测试用来枚举 ``/api`` 接口。"""
    return tuple(sorted({route.pattern for route in API_ROUTES}))


def match(method, path):
    """按 :data:`API_ROUTES` 匹配一次请求；永远返回 :class:`Match`，不抛。"""
    parts = _segments(path)
    allowed = []
    for route, pattern in _COMPILED:
        params = _bind(pattern, parts)
        if params is None:
            continue
        allowed.append(route.method)
        if route.method == method:
            return Match(route.action, params, tuple(allowed))
    return Match(None, {}, tuple(allowed))


def _segments(path):
    """URL 路径切段；不以 ``/`` 开头或有空段（``//``、结尾 ``/``）返回空元组。"""
    if not isinstance(path, str) or not path.startswith("/"):
        return ()
    parts = tuple(path[1:].split("/"))
    return parts if all(parts) else ()


def _bind(pattern, parts):
    """模板与路径逐段对齐；对上了返回参数表，对不上返回 ``None``。"""
    if len(pattern) != len(parts):
        return None
    params = {}
    for name, part in zip(pattern, parts):
        if name.startswith("{") and name.endswith("}"):
            params[name[1:-1]] = part
        elif name != part:
            return None
    return params
