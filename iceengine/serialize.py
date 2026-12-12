"""把一次运行序列化成平台用的 JSON 结构。

pandas / numpy 不强制依赖：只有 ``sys.modules`` 里已经加载了它们，
才走 DataFrame / Series / ndarray 分支。
"""

import json
import math
import sys
from datetime import datetime

from . import __version__
from . import env as env_mod

MAX_DEPTH = 100  # 超过就降级成 repr：畸形嵌套不能把整轮结果打崩
REPR_CHARS = 500


def serialize(execution, error=None, *, max_rows, max_bytes):
    """一次运行（成功或执行期失败）的载荷；error 是 run_once 抛出的异常。"""
    if error is not None:
        failed_id = getattr(error, "node_id", None)
        message = str(error)
        errors = [message]
    elif execution.errors:
        failed_id, message = next(iter(execution.errors.items()))
        errors = [f"节点 {failed_id}：{message}"]
    else:
        failed_id = message = None
        errors = []

    rows = max_rows
    while True:
        payload = _payload(execution, errors, failed_id, message, rows)
        if _size(payload) <= max_bytes or rows == 0:
            return payload
        rows //= 2


def _payload(execution, errors, failed_id, message, max_rows):
    return {
        "ok": not errors,
        "flow": _flow(
            execution.workflow.name,
            execution.run_id or env_mod.new_run_id(),
            execution.started_at,
            execution.finished_at,
            execution.duration_ms,
        ),
        "errors": list(errors),
        "order": list(execution.order),
        "nodes": _nodes(execution, failed_id, message, max_rows),
    }


def _flow(name, run_id, started_at, finished_at, duration_ms):
    now = datetime.now().astimezone()
    return {
        "name": name or "",
        "run_id": run_id,
        "engine": __version__,
        "started_at": (started_at or now).isoformat(timespec="milliseconds"),
        "finished_at": (finished_at or now).isoformat(timespec="milliseconds"),
        "duration_ms": round(duration_ms or 0.0, 1),
    }


def node_items(execution, failed_id, message, convert):
    """按拓扑序列出已执行节点与失败节点；未执行节点跳过。

    ``convert`` 决定输出值怎么落地：serialize 用完整转换，CLI 用 ``preview``。
    """
    nodes = []
    for node_id in execution.order:
        node = execution.workflow.nodes[node_id]
        item = {
            "id": node_id,
            "component": node.entry.full_name,
            "ms": 0.0,
            "outputs": {},
            "error": None,
        }
        result = execution.results.get(node_id)
        if result is not None:
            item["ms"] = round(result.ms, 2)
            item["outputs"] = {
                port: convert(value) for port, value in result.outputs.items()
            }
        elif node_id == failed_id:
            item["error"] = message
        else:
            continue
        nodes.append(item)
    return nodes


def _nodes(execution, failed_id, message, max_rows):
    return node_items(
        execution, failed_id, message, lambda value: _value(value, max_rows)
    )


def _value(value, max_rows, seen=None, depth=0):
    if depth > MAX_DEPTH:
        return {"type": "repr", "value": "<嵌套过深>"}
    np = sys.modules.get("numpy")
    if np is not None and isinstance(value, np.generic):
        return _value(value.item(), max_rows, seen, depth)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (list, tuple, dict)):
        if seen is None:
            seen = set()
        if id(value) in seen:
            return {"type": "repr", "value": "<循环引用>"}
        seen.add(id(value))
        try:
            if isinstance(value, dict):
                return {
                    _text(str(key)): _value(item, max_rows, seen, depth + 1)
                    for key, item in value.items()
                }
            return [_value(item, max_rows, seen, depth + 1) for item in value]
        finally:
            seen.discard(id(value))

    pd = sys.modules.get("pandas")
    if pd is not None:
        if isinstance(value, pd.DataFrame):
            return {
                "type": "DataFrame",
                "rows": len(value),
                "columns": [_text(str(column)) for column in value.columns],
                "data": [
                    [_value(cell, max_rows, seen, depth + 1) for cell in row]
                    for row in value.head(max_rows).itertuples(index=False, name=None)
                ],
                "truncated": len(value) > max_rows,
            }
        if isinstance(value, pd.Series):
            return {
                "type": "Series",
                "name": None if value.name is None else _text(str(value.name)),
                "length": len(value),
                "data": [
                    _value(item, max_rows, seen, depth + 1)
                    for item in value.head(max_rows).tolist()
                ],
                "truncated": len(value) > max_rows,
            }

    if np is not None and isinstance(value, np.ndarray):
        if value.ndim == 0:
            data = _value(value.item(), max_rows, seen, depth + 1)
            truncated = False
        else:
            data = _value(value[:max_rows].tolist(), max_rows, seen, depth + 1)
            truncated = value.shape[0] > max_rows
        return {
            "type": "ndarray",
            "shape": list(value.shape),
            "dtype": str(value.dtype),
            "data": data,
            "truncated": truncated,
        }

    return {"type": "repr", "value": _text(str(value)[:REPR_CHARS])}


def _text(value):
    """孤立代理项转成 ``\\ud800`` 字面量，保证结果能按 UTF-8 编码。"""
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _size(payload):
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
