"""官方钩子：把每一轮运行写成一条记录（记录格式见 docs/CONTRACT.md §9.8 / §10）。

    python -m engine run --hook hooks/run_log -e run_log_dir=runs <工作流>

**一次运行一个文件**：``<run_log_dir>/<run_id>.json``，内容是 §10 那一个 JSON 对象。
同一张图可能同时有多个 worker 进程（每次 init 起新进程，``python -m wfplatform run``
也会另起一个跑同一张图），所以不追加共享文件——各写各的文件、原子替换，谁都不会
串到谁的半行上。保留与清理是读取方的事。

只注册 ``workflow_loaded``（只读留原始 JSON，用来算末端节点）与 ``env_ready``
（只读留合并后的 ``env``，脱敏后入档），并定义 ``serve(execution)`` 驱动整轮：
先 ``execution.run_all()``，再在 ``finally`` 里写记录。用 ``serve`` 而不是 ``run_end``
是因为 ``run_once`` 不发 ``run_end``（§9.3），常驻调用方（运行平台）走的是
「prepare 一次、run_once 多轮」，只有 ``serve`` 两条路都记得到，且引擎零改动。

硬约束（§9.8）：

1. 写记录的任何失败一律自己吞掉——往 stderr 打一行警告、放弃本条、**绝不外抛**
   （§9.2：回调抛异常 = 中止整个运行）；反过来 ``execution.run_all()`` 抛出的
   运行期异常**原样上抛**，那是运行结果，不是日志故障。
2. 只读 ``execution``：不碰 ``values`` / ``results`` / ``status`` / ``errors`` 的内容，
   不改运行结果。
3. 一次运行一个文件，原子写（同目录临时文件 + ``os.replace``）：不追加、不重写
   别人的文件、不合并。
4. ``duration_ms`` 自己测：``execution.duration_ms`` 在 ``serve`` 返回之后才填。
5. 不能与 ``http_debug`` 同时用（v1 只有一个 ``--hook``）：需要交互调试的会话
   不要挂 ``run_log``。
"""

import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from engine.preview import preview

VERSION = 1
DEFAULT_MAX_CHARS = 600
RECORD_MAX_BYTES = 256 * 1024
TRUNCATED_MARK = "…(截断)"
OMITTED_BODY = "<过长，已省略>"
REDACTED = "<redacted>"

# 钩子自己的配置不是这次运行的输入，不许混进记录的 input.env：
# env_ready 给的是「工作流 env + -e」的合并结果，-e 里这几个也会在里面。
CONFIG_KEYS = frozenset(
    ("run_log_dir", "run_log_label", "run_log_source", "run_log_max_chars")
)

# §10 的脱敏键名，大小写不敏感
_SECRET = re.compile(
    r"token|secret|password|passwd|credential|api_key|apikey|access_key",
    re.IGNORECASE,
)

# 文件名里只留安全字符：run_id 由引擎生成，这里只是不让任何意外值跳出目录
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")

# 进程内状态：v1 一次运行只加载一个 --hook，一个钩子实例只管一个目录
_state = {
    "dir": None,
    "label": None,
    "source": None,
    "max_chars": DEFAULT_MAX_CHARS,
    "workflow": None,
    "env": {},
}


def install(ctx):
    """检查配置（配错立刻报错退出，一次运行都不发生）并注册两个只读事件。"""
    max_chars = _checked_max_chars()  # 先验纯配置，配错了别留下空目录
    directory = _checked_dir()
    _state.update(
        dir=directory,
        label=os.environ.get("run_log_label") or None,
        source=os.environ.get("run_log_source") or None,
        max_chars=max_chars,
        workflow=None,
        env={},
    )
    ctx.on("workflow_loaded", _remember_workflow)
    ctx.on("env_ready", _remember_env)


def serve(execution):
    """驱动整轮：跑完（或抛）之后写记录；运行期异常原样上抛，写记录的失败不外抛。"""
    started = time.perf_counter()
    error = None
    try:
        execution.run_all()
    except BaseException as exc:  # 这是运行结果，不是日志故障：先记下原因，再原样抛
        error = exc
        raise
    finally:
        _write(execution, (time.perf_counter() - started) * 1000.0, error)


# -- 配置检查 ------------------------------------------------------------

def _checked_dir():
    """``run_log_dir`` 必需；缺、建不出来或不可写都当场报错退出。"""
    raw = os.environ.get("run_log_dir")
    if not raw:
        raise RuntimeError(
            "run_log 钩子必须用 -e run_log_dir=<记录目录> 指定输出目录"
        )
    directory = Path(raw)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        _probe(directory)
    except OSError as exc:
        raise RuntimeError(
            f"run_log 钩子的记录目录不可写：{directory}（{exc.strerror or exc}）"
        ) from exc
    return directory


def _probe(directory):
    """真写一个临时文件再挪走删掉：只看权限位在 Windows 上判断不了可写。"""
    probe = directory / f".run_log-probe-{os.getpid()}-{os.urandom(4).hex()}"
    moved = probe.with_name(probe.name + ".rename")
    try:
        with open(probe, "w", encoding="utf-8") as stream:
            stream.write("ok")
        os.replace(probe, moved)  # 原子写还要目录可写，顺手一起验
    finally:
        for path in (probe, moved):
            try:
                path.unlink()
            except OSError:
                pass


def _checked_max_chars():
    """``run_log_max_chars`` 可选，默认 600；给了就必须是正整数。"""
    raw = os.environ.get("run_log_max_chars")
    if not raw:
        return DEFAULT_MAX_CHARS
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"run_log_max_chars 必须是正整数，实际 {raw!r}") from None
    if value <= 0:
        raise RuntimeError(f"run_log_max_chars 必须是正整数，实际 {raw!r}")
    return value


# -- 只读事件 ------------------------------------------------------------

def _remember_workflow(data, execution):
    """原始工作流 JSON 只读留一份，用来算末端节点；不写回 data。"""
    workflow = data.get("workflow")
    _state["workflow"] = workflow if isinstance(workflow, dict) else None


def _remember_env(data, execution):
    """合并后的运行环境（工作流 env + -e）留一份，落盘前脱敏；不写回 data。"""
    env = data.get("env")
    _state["env"] = dict(env) if isinstance(env, dict) else {}


# -- 记录 ----------------------------------------------------------------

def _write(execution, duration_ms, error):
    """原子写一条记录；任何失败都只打一行警告，绝不外抛（§9.8 第 1 条）。"""
    try:
        record = _record(execution, duration_ms, error)
        text = _dump(record)
        if _oversize(text):
            # §10 第二步：预览正文换成占位符，端口名留着
            _omit_previews(record)
            text = _dump(record)
        if _oversize(text):
            _warn(f"记录超过 {RECORD_MAX_BYTES // 1024} KiB，本轮不写")
            return
        _atomic_write(_target(execution), text + "\n")
    except Exception as exc:  # 磁盘满、编码错、序列化炸……都只是日志故障
        _warn(f"写运行记录失败：{type(exc).__name__}：{exc}")


def _target(execution):
    """``<run_log_dir>/<run_id>.json``；run_id 缺失时才用时间戳兜底，绝不写空名。"""
    run_id = getattr(execution, "run_id", None)
    if not isinstance(run_id, str) or not run_id:
        run_id = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    return _state["dir"] / f"{_UNSAFE.sub('_', run_id)}.json"


def _atomic_write(path, text):
    """同目录临时文件写完 fsync 再 replace：读取方要么看不见，要么看见完整一条。"""
    tmp = path.with_name(f"{path.name}.tmp-{os.urandom(4).hex()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _record(execution, duration_ms, error):
    """按 §10 组一条记录：字段名与类型逐字对齐，不自创字段。"""
    truncated = False
    output = {}
    for node_id in _end_nodes(execution):
        result = execution.results.get(node_id)
        if result is None:  # 没跑到的末端节点没有输出，整条不出现
            continue
        ports = {}
        for port, value in result.outputs.items():
            text, cut = _port_preview(value)
            truncated = truncated or cut
            ports[port] = text
        if ports:  # 无值的端口不出现
            output[node_id] = ports

    # §9.4 的判据：本轮有异常 或 errors 非空 就是 failed
    failed = error is not None or bool(execution.errors)
    return {
        "v": VERSION,
        "run_id": getattr(execution, "run_id", None) or "",
        "status": "failed" if failed else "ok",
        "started_at": _started_at(execution),
        # 留 3 位小数：极短的运行（亚毫秒）四舍五入到 1 位会变成 0.0，
        # 而契约测试要求 duration_ms 是正数、且不超过 Execution.duration_ms。
        "duration_ms": round(duration_ms, 3),
        "label": _state["label"],
        "source": _state["source"],
        "input": {"env": _env_record()},
        "output": output,
        "errors": {
            str(node_id): str(reason)
            for node_id, reason in execution.errors.items()
        },
        "error": None if error is None else str(error),
        "truncated": truncated,
    }


def _port_preview(value):
    """单个端口的预览 + 两级截断里的第一级（按字符，不按字节）。"""
    try:
        text = preview(value)
    except Exception as exc:  # 某个值的 repr 炸了不该带走整条记录
        return f"<无法预览：{type(value).__name__}：{exc}>", False
    limit = _state["max_chars"]
    if len(text) > limit:
        return text[:limit] + TRUNCATED_MARK, True
    return text, False


def _started_at(execution):
    """带时区的 ISO 8601，取自 execution.started_at。"""
    started = getattr(execution, "started_at", None)
    if not isinstance(started, datetime):  # 不经过 run_once 直接调 serve 的调用方
        started = datetime.now().astimezone()
    # 契约 §10 只要求「带时区的 ISO 8601，取自 execution.started_at」，没规定精度；
    # 这里保留全精度，别退回截毫秒（截了就跟 Execution.started_at 对不上）。
    return started.isoformat()


def _env_record():
    """``input.env``：钩子自己的配置剔掉，命中脱敏键名的值换成占位符。"""
    env = {}
    for key, value in _state["env"].items():
        if str(key) in CONFIG_KEYS:
            continue
        env[key] = REDACTED if _SECRET.search(str(key)) else value
    return env


def _end_nodes(execution):
    """末端节点：工作流 JSON 里出度为 0 的节点，按拓扑序（§10）。

    出度只能从原始 JSON 的连线看——``execution.workflow`` 的 ``NodeSpec`` 只留入边，
    所以留的是 ``workflow_loaded`` 的原始对象。只读，不写回。
    """
    workflow = _state["workflow"]
    if not isinstance(workflow, dict):
        return []
    sources = set()
    nodes = workflow.get("nodes")
    for node in nodes if isinstance(nodes, list) else ():
        links = node.get("inputs") if isinstance(node, dict) else None
        for link in links.values() if isinstance(links, dict) else ():
            if isinstance(link, dict) and isinstance(link.get("from"), str):
                sources.add(link["from"])
    return [node_id for node_id in execution.order if node_id not in sources]


def _omit_previews(record):
    """整条记录过大：预览正文换成占位符，端口名留着（§10 第二步）。"""
    output = record.get("output")
    for ports in output.values() if isinstance(output, dict) else ():
        for port in ports:
            ports[port] = OMITTED_BODY
    record["truncated"] = True


def _oversize(text):
    return len(text.encode("utf-8")) > RECORD_MAX_BYTES


def _dump(record):
    return json.dumps(record, ensure_ascii=False)


def _warn(message):
    """一行警告到 stderr；连 stderr 都写不了也不许把运行带崩。"""
    try:
        print(f"[run_log] {message}", file=sys.stderr)
    except Exception:
        try:
            sys.stderr.write("[run_log] warning\n")
        except Exception:
            pass
