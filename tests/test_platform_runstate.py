"""方案 A：platform 进程层状态与资源（`GET /api/graphs/<uuid>` 的 `run` 字段）契约测试。

只按契约写（内部方案 A 规范），不按实现写；契约要求的东西缺失就是红，不再把缺失当 SKIP。

覆盖：
1. `run` 字段形状：键恰好 `{state, started_at, elapsed_ms, pid, cpu_ms, peak_rss_mb, timeout_s}`
   （`timeout_s` 只在 `state=="timeout"` 时是正整数秒，其余状态一律 `null`），
   现有字段一个不少；
2. 状态机：没跑过 `idle`（六个细节全 null）→ 跑的过程中 `running`（`elapsed_ms` 递增、
   `pid` 是整数）→ 成功 `ended` / 失败 `failed` / 执行超时 `timeout`；
3. 超时与失败必须是两个取值，不许靠 error 文案区分；
4. 取不到资源是 `null`，不是 `0`；
5. `/runs`、`/runs/<run_id>`、`DELETE /runs`、`/flow` 不回归（完整 14 条在
   `tests/test_platform_runs.py`，这里只做形状抽查）；
6. 白盒（P2-1 / P2-2，只有这两条按实现写）：子进程崩溃的错误文案带上已脱敏的
   stderr 尾部；`Manager.delete` 与 `run` 同锁顺序（先 `graph.lock` 再 `self._lock`），
   会等进行中的 run 释放锁，删完后新请求拿到 NotFound；
7. 红线：历史批次 `engine/` 与 `hooks/` 零改动；当前 `iceengine/` 无未提交改动、`wfplatform` 不 import `hooks`。

`RUN_TIMEOUT` 调小靠**测试自己的注入方式**：把一份 `sitecustomize.py` 放进临时目录并置于
`PYTHONPATH` 首位，进程启动即把 `wfplatform.config.RUN_TIMEOUT` 改成 1 秒——不要求实现为
测试加开关，也不碰任何产品文件。

直接运行：python tests/test_platform_runstate.py

验收用：WF_TEST_PLATFORM_ROOT=<目录> 可以指向一份 staging 平台（默认跑仓库里的 wfplatform），
用来确认这些用例真的咬得住错误。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _entry in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from _harness import (
    check,
    expect_raises,
    free_port,
    port_open,
    run_cases,
    wait_until,
    write_zip,
)

PLATFORM_ROOT = Path(os.environ.get("WF_TEST_PLATFORM_ROOT") or ROOT)

_ABS_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|^\\\\|(?<!:)//|~[\\/])")

RUN_KEYS = {"state", "started_at", "elapsed_ms", "pid", "cpu_ms", "peak_rss_mb", "timeout_s"}
# 「细节字段」＝除 state 之外的六个，idle / 重启后必须全 null
RUN_DETAIL_KEYS = ("started_at", "elapsed_ms", "pid", "cpu_ms", "peak_rss_mb", "timeout_s")
STATES = {"idle", "running", "ended", "failed", "timeout"}
DETAIL_KEYS = {"uuid", "name", "created_at", "status", "error", "last_result"}
DETAIL_KEY_IN_RUN = "run"

# 红线比对区间：方案 A 那一批。6247704 = 它的基线 main 合并点，cc3189a = 它的 merge commit，
# 两个都已冻结。用固定区间而不是 ``..HEAD``：``hooks/run_log`` 是我们的产品代码，后续批次
# 合法改它不该触发这条「历史事实」红线。
BASE_COMMIT = "6247704"
BATCH_COMMIT = "cc3189a"

_SERVERS = {}
_PROOFS = {}
_TIMEOUT_PROOF = {}

_PLUGIN_SOURCE = '''\
import time

from iceengine.public import Component

PLUGIN_NAME = "rs1"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "运行状态测试"


class Echo(Component):
    name = "Echo"
    title = "回声"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        pass

    def invoke(self):
        return {"value": "hello"}


class Sleep(Component):
    name = "Sleep"
    title = "睡一会儿"

    @staticmethod
    def config_schema():
        return {"seconds": {"type": "number", "default": 1.0}}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        self.seconds = config["seconds"]

    def invoke(self):
        time.sleep(self.seconds)
        return {"value": f"slept {self.seconds}"}


class PathNode(Component):
    name = "PathNode"
    title = "带路径配置"

    @staticmethod
    def config_schema():
        return {
            "path": {"type": "string", "default": ""},
            "seconds": {"type": "number", "default": 0.0},
        }

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        self.path = config["path"]
        self.seconds = config["seconds"]

    def invoke(self):
        return {"value": f"read {self.path} ({self.seconds}s)"}


class Boom(Component):
    name = "Boom"
    title = "必炸"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        pass

    def invoke(self):
        raise RuntimeError("BOOM-SENTINEL 节点炸了")


COMPONENTS = [Echo, Sleep, Boom, PathNode]
'''


# ---------------------------------------------------------------------------
# 平台实例（子进程 + 临时 DATA_DIR），可按名字起多份（默认一份 + 超时一份）
# ---------------------------------------------------------------------------

def _boot(name="default", *, run_timeout=None):
    if name in _SERVERS:
        return _SERVERS[name]
    tmp = Path(tempfile.mkdtemp(prefix=f"platform_runstate_{name}_"))
    data = tmp / "data"
    workspace = tmp / "workspace"
    data.mkdir()
    workspace.mkdir()
    port = free_port()
    env = dict(os.environ)
    env.update(
        {
            "PLATFORM_PORT": str(port),
            "PLATFORM_DATA_DIR": str(data),
            "PLATFORM_WORKSPACE_DIR": str(workspace),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    paths = [str(PLATFORM_ROOT)]
    if run_timeout is not None:
        patch = tmp / "patch"
        patch.mkdir()
        (patch / "sitecustomize.py").write_text(
            "import wfplatform.config as _config\n"
            f"_config.RUN_TIMEOUT = {run_timeout}\n",
            encoding="utf-8",
        )
        paths.insert(0, str(patch))
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)

    log_path = tmp / "platform.log"
    handle = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "wfplatform"],
        cwd=str(PLATFORM_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=handle,
        stderr=subprocess.STDOUT,
    )
    state = {
        "proc": proc,
        "handle": handle,
        "port": port,
        "tmp": tmp,
        "data": data,
        "log": log_path,
        "timeout": run_timeout,
    }
    _SERVERS[name] = state
    if not wait_until(lambda: port_open(port), 30):
        text = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        _stop(name)
        raise AssertionError(f"平台（{name}）没在 30 秒内监听 {port}；输出：{text!r}")
    return state


def _stop(name="default"):
    state = _SERVERS.pop(name, None)
    if state is None:
        return
    proc = state["proc"]
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    state["handle"].close()
    shutil.rmtree(state["tmp"], ignore_errors=True)


def _restart(name="default"):
    """同一个 DATA_DIR 重启平台：用来验「重启后没跑过的图资源是 null」。"""
    state = _SERVERS[name]
    proc = state["proc"]
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    state["handle"].close()
    port = free_port()
    env = dict(os.environ)
    env.update(
        {
            "PLATFORM_PORT": str(port),
            "PLATFORM_DATA_DIR": str(state["data"]),
            "PLATFORM_WORKSPACE_DIR": str(state["tmp"] / "workspace"),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    paths = [str(PLATFORM_ROOT)]
    if state["timeout"] is not None:
        patch = state["tmp"] / "patch"
        paths.insert(0, str(patch))
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    handle = open(state["log"], "ab")
    state["handle"] = handle
    state["proc"] = subprocess.Popen(
        [sys.executable, "-u", "-m", "wfplatform"],
        cwd=str(PLATFORM_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=handle,
        stderr=subprocess.STDOUT,
    )
    state["port"] = port
    if not wait_until(lambda: port_open(port), 30):
        text = state["log"].read_text(encoding="utf-8", errors="replace")[-2000:]
        raise AssertionError(f"平台（{name}）重启后没监听 {port}；输出：{text!r}")


def _request(name, method, path, body=None, content_type=None, timeout=120.0):
    if name not in _SERVERS:
        _boot(name)
    state = _SERVERS[name]
    headers = {"Host": f"127.0.0.1:{state['port']}"}
    if content_type:
        headers["Content-Type"] = content_type
    if body is None:
        body = b""
    headers["Content-Length"] = str(len(body))
    connection = HTTPConnection("127.0.0.1", state["port"], timeout=timeout)
    try:
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for key, value in headers.items():
            connection.putheader(key, value)
        connection.endheaders(body or None)
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8", errors="replace")
    finally:
        connection.close()


def _json(name, method, path, body=None, content_type=None, timeout=120.0):
    status, raw = _request(name, method, path, body, content_type, timeout)
    try:
        return status, json.loads(raw)
    except ValueError:
        raise AssertionError(f"{method} {path} 的响应不是 JSON：{raw[:400]!r}") from None


# ---------------------------------------------------------------------------
# 图包
# ---------------------------------------------------------------------------

def _graph_zip(directory, flow, plugin_prelude=""):
    """图包。``plugin_prelude`` 插在 components.py 最前面：给「初始化慢」的用例用。"""
    path = write_zip(
        directory,
        "graph.zip",
        {
            "flow.json": json.dumps(flow, ensure_ascii=False),
            "plugins/rs1/__init__.py": "",
            "plugins/rs1/components.py": plugin_prelude + _PLUGIN_SOURCE,
            "plugins/rs1/types.py": 'TYPES = {"num": "数字"}\n',
        },
    )
    return path.read_bytes()


def _flow(component, config=None, name="运行状态用例"):
    return {
        "name": name,
        "nodes": [
            {
                "id": "n1",
                "plugin": "rs1",
                "component": component,
                "config": config or {},
                "inputs": {},
            }
        ],
    }


def _submit(name, flow, plugin_prelude=""):
    if name not in _SERVERS:
        _boot(name)
    state = _SERVERS[name]
    status, payload = _json(
        name,
        "POST",
        "/api/graphs",
        body=_graph_zip(state["tmp"], flow, plugin_prelude),
        content_type="application/zip",
    )
    check(status == 201, f"提交图包应 201，实际 {status}：{payload!r}")
    check(isinstance(payload, dict) and payload.get("uuid"), f"应回 uuid：{payload!r}")
    return payload["uuid"]


def _graph_ready(name, uuid, timeout=90.0):
    wait_until(
        lambda: _json(name, "GET", f"/api/graphs/{uuid}")[1].get("status")
        not in ("pending", "initializing"),
        timeout,
    )
    status, meta = _json(name, "GET", f"/api/graphs/{uuid}")
    check(status == 200, f"详情应 200，实际 {status}：{meta!r}")
    return meta


def _detail(name, uuid):
    status, payload = _json(name, "GET", f"/api/graphs/{uuid}")
    check(status == 200, f"详情应 200，实际 {status}：{payload!r}")
    return payload


def _run_block(detail):
    block = detail.get(DETAIL_KEY_IN_RUN)
    check(
        isinstance(block, dict),
        f"GET /api/graphs/<uuid> 必须多出 run 对象（方案 A），实际 {block!r}；"
        f"顶层键：{sorted(detail)}",
    )
    return block


def _require_run_state(name="default"):
    """拿到一张详情里 run 状态子键齐全的图（缺就由读它的用例直接红）。"""
    if name in _PROOFS:
        return _PROOFS[name]
    uuid = _submit(name, _flow("Echo"))
    detail = _detail(name, uuid)
    _run_block(detail)
    _PROOFS[name] = uuid
    return uuid


def _timed_run(name, uuid, timeout=120.0):
    """后台线程发 POST /run，主线程按 0.2 秒采样详情，返回 (采样列表, 运行响应)。"""
    box = {}
    samples = []

    def runner():
        box["result"] = _json(name, "POST", f"/api/graphs/{uuid}/run", timeout=timeout)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout
    while thread.is_alive() and time.monotonic() < deadline:
        try:
            samples.append(_json(name, "GET", f"/api/graphs/{uuid}")[1])
        except AssertionError:
            pass
        time.sleep(0.2)
    thread.join(timeout=timeout)
    check("result" in box, f"POST /run 没有在 {timeout} 秒内返回")
    return samples, box["result"]


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ---------------------------------------------------------------------------
# 1. run 字段形状
# ---------------------------------------------------------------------------

def case_detail_has_run_block():
    """详情响应：现有字段一个不少、形状不变，另加 run（键恰好七个、state 取值合法）。"""
    uuid = _require_run_state()
    detail = _detail("default", uuid)
    check(
        set(detail) == DETAIL_KEYS | {DETAIL_KEY_IN_RUN},
        f"详情顶层键应恰好是现有六键 + run，多 {sorted(set(detail) - DETAIL_KEYS - {DETAIL_KEY_IN_RUN})}、"
        f"缺 {sorted(DETAIL_KEYS | {DETAIL_KEY_IN_RUN} - set(detail))}",
    )
    check(detail["uuid"] == uuid, f"uuid 不该变：{detail['uuid']!r}")
    check(isinstance(detail["name"], str), f"name 仍是字符串：{detail['name']!r}")
    check(isinstance(detail["created_at"], str), f"created_at 仍是字符串：{detail['created_at']!r}")
    check(isinstance(detail["status"], str), f"status 仍是字符串：{detail['status']!r}")
    block = _run_block(detail)
    check(
        set(block) == RUN_KEYS,
        f"run 的键应恰好 {sorted(RUN_KEYS)}（含 timeout_s），实际 {sorted(block)}",
    )
    check(
        block["state"] in STATES,
        f"state 只能取 {sorted(STATES)}，实际 {block['state']!r}",
    )


# ---------------------------------------------------------------------------
# 2. 状态机
# ---------------------------------------------------------------------------

def case_idle_before_any_run():
    """刚提交、还没跑过：state=idle，六个细节字段（含 timeout_s）全是 null（不是 0、不是空串）。"""
    uuid = _require_run_state()
    block = _run_block(_detail("default", uuid))
    check(block["state"] == "idle", f"没跑过应是 idle，实际 {block['state']!r}")
    for key in RUN_DETAIL_KEYS:
        check(
            block[key] is None,
            f"没跑过时 {key} 必须是 null，实际 {block[key]!r}"
            f"（造 0 / 空串都算违约：null 与 0 语义不同）",
        )


def case_running_state_and_resources():
    """跑的过程中：state=running、elapsed_ms 递增、pid 是整数、cpu_ms/peak_rss_mb 有值。"""
    uuid = _require_run_state()
    check(
        _graph_ready("default", uuid)["status"] == "ready",
        "夹具的图应先就绪",
    )
    slow = _submit("default", _flow("Sleep", {"seconds": 3.0}))
    check(_graph_ready("default", slow)["status"] == "ready", "慢图应先就绪")

    samples, (status, payload) = _timed_run("default", slow)
    check(status == 200, f"POST /run 应 200，实际 {status}：{payload!r}")
    check(payload.get("ok") is True, f"这一轮应成功：{payload!r}")

    running = [entry for entry in samples if entry.get("run", {}).get("state") == "running"]
    check(
        len(running) >= 2,
        f"图跑 3 秒、采样 0.2 秒一次，应至少采到两次 running，实际 {len(running)} 次；"
        f"采到的 state：{[entry.get('run', {}).get('state') for entry in samples]}",
    )
    first = running[0]["run"]
    last = running[-1]["run"]
    check(isinstance(first["started_at"], str), f"running 时 started_at 应有值：{first['started_at']!r}")
    started = datetime.fromisoformat(first["started_at"])
    check(
        started.tzinfo is not None and started.utcoffset() is not None,
        f"started_at 要带时区：{first['started_at']!r}",
    )
    elapsed = [entry["run"]["elapsed_ms"] for entry in running]
    for value in elapsed:
        check(_is_int(value), f"elapsed_ms 应是整数毫秒，实际 {value!r}")
        check(value >= 0, f"elapsed_ms 不该是负数：{value!r}")
    check(
        all(later >= earlier for earlier, later in zip(elapsed, elapsed[1:])),
        f"elapsed_ms 不该倒退：{elapsed}",
    )
    check(
        last["elapsed_ms"] > first["elapsed_ms"],
        f"两次采样之间 elapsed_ms 必须递增（说明它按现在的时间在走）："
        f"{first['elapsed_ms']} -> {last['elapsed_ms']}（全部采样 {elapsed}）",
    )
    pids = {entry["run"]["pid"] for entry in running}
    check(len(pids) == 1, f"同一次运行的 pid 不该变：{pids}")
    pid = pids.pop()
    check(_is_int(pid) and pid > 0, f"pid 应是正整数，实际 {pid!r}")
    for key in ("cpu_ms", "peak_rss_mb"):
        check(
            _is_number(first[key]) and first[key] is not None,
            f"running 时 {key} 应有采样值（取不到才是 null，不许造 0），"
            f"实际 {first[key]!r}",
        )
    check(_is_int(first["cpu_ms"]), f"cpu_ms 应是整数毫秒，实际 {first['cpu_ms']!r}")
    check(
        first["timeout_s"] is None,
        f"running 时 timeout_s 必须是 null：{first['timeout_s']!r}",
    )
    check(first["cpu_ms"] >= 0, f"cpu_ms 不该是负数：{first['cpu_ms']!r}")
    check(
        float(first["peak_rss_mb"]) > 0,
        f"peak_rss_mb 应大于 0（一个活着的 python 子进程不可能 0 MB），"
        f"实际 {first['peak_rss_mb']!r}",
    )
    check(
        isinstance(first["peak_rss_mb"], float),
        f"peak_rss_mb 应带一位小数（float），实际 {type(first['peak_rss_mb']).__name__}",
    )

    ended = _run_block(_detail("default", slow))
    check(ended["state"] == "ended", f"跑完应是 ended，实际 {ended['state']!r}")
    check(_is_int(ended["elapsed_ms"]), f"结束后 elapsed_ms 仍是整数：{ended['elapsed_ms']!r}")
    check(
        ended["elapsed_ms"] >= last["elapsed_ms"],
        f"总时长应不小于最后一次采样：{ended['elapsed_ms']} < {last['elapsed_ms']}",
    )
    check(
        ended["started_at"] == first["started_at"],
        f"started_at 是这一轮开始时间，跑完不该变：{first['started_at']!r} -> {ended['started_at']!r}",
    )
    check(
        ended["pid"] == pid,
        f"跑完后 pid 仍是那个常驻子进程：{pid} -> {ended['pid']!r}",
    )
    check(
        _is_int(ended["cpu_ms"]) and ended["cpu_ms"] >= last["cpu_ms"],
        f"结束时的 cpu_ms 应是整数且不小于运行中最后一次采样"
        f"（Windows 计时粒度 15.6ms，不要求逐次递增）："
        f"运行中 {last['cpu_ms']!r} -> 结束 {ended['cpu_ms']!r}",
    )
    check(
        _is_number(ended["peak_rss_mb"]) and ended["peak_rss_mb"] >= first["peak_rss_mb"],
        f"结束时的 peak_rss_mb 不应小于运行中采样（峰值只增不减）："
        f"{first['peak_rss_mb']!r} -> {ended['peak_rss_mb']!r}",
    )


def case_ended_state_detail():
    """跑成功 → ended；last_result 形状不变且 ok=true。"""
    uuid = _require_run_state()
    graph_name = "ended 用例图"
    uuid = _submit("default", _flow("Echo", name=graph_name))
    check(_graph_ready("default", uuid)["status"] == "ready", "图应先就绪")
    status, payload = _json("default", "POST", f"/api/graphs/{uuid}/run")
    check(status == 200, f"POST /run 应 200，实际 {status}：{payload!r}")
    check(payload.get("ok") is True, f"这一轮应成功：{payload!r}")

    detail = _detail("default", uuid)
    block = _run_block(detail)
    check(block["state"] == "ended", f"成功的一轮应是 ended，实际 {block['state']!r}")
    check(isinstance(block["started_at"], str), f"ended 时 started_at 应有值：{block['started_at']!r}")
    check(_is_int(block["elapsed_ms"]), f"ended 时 elapsed_ms 应是整数：{block['elapsed_ms']!r}")
    last = detail.get("last_result")
    check(isinstance(last, dict), f"last_result 形状不该变（对象）：{last!r}")
    check(last.get("ok") is True, f"last_result.ok 应为 true：{last!r}")
    check(
        set(last) == {"ok", "run_id", "duration_ms"},
        f"last_result 的键不该变：{sorted(last)}",
    )
    check(
        block["timeout_s"] is None,
        f"ended 时 timeout_s 必须是 null（只有超时才给值）：{block['timeout_s']!r}",
    )


def case_failed_state():
    """跑失败（运行期异常）→ state=failed，last_result.ok=false。"""
    _require_run_state()
    uuid = _submit("default", _flow("Boom", name="failed 用例图"))
    check(_graph_ready("default", uuid)["status"] == "ready", "必炸的图也应先就绪")
    status, payload = _json("default", "POST", f"/api/graphs/{uuid}/run")
    check(status == 200, f"运行期失败仍是 200（结构化结果），实际 {status}：{payload!r}")
    check(payload.get("ok") is False, f"这一轮应失败：{payload!r}")

    detail = _detail("default", uuid)
    block = _run_block(detail)
    check(block["state"] == "failed", f"运行期异常应是 failed，实际 {block['state']!r}")
    last = detail.get("last_result")
    check(isinstance(last, dict) and last.get("ok") is False, f"last_result.ok 应为 false：{last!r}")
    check(
        _is_int(block["elapsed_ms"]) and block["elapsed_ms"] >= 0,
        f"失败的一轮也要有耗时（整数毫秒）：{block['elapsed_ms']!r}",
    )
    check(
        isinstance(block["started_at"], str),
        f"失败的一轮也要记开始时间：{block['started_at']!r}",
    )
    check(
        block["timeout_s"] is None,
        f"failed 时 timeout_s 必须是 null（只有超时才给值）：{block['timeout_s']!r}",
    )


def case_timeout_distinct_from_failed():
    """执行超时 → state=timeout，必须与 failed 是两个取值（不靠 error 文案区分）。"""
    _boot("timeout", run_timeout=1)
    uuid = _require_run_state("timeout")
    check(uuid, "超时平台的探针图应提交成功")
    slow = _submit("timeout", _flow("Sleep", {"seconds": 15.0}, name="超时用例图"))
    check(_graph_ready("timeout", slow)["status"] == "ready", "慢图应先就绪")

    started = time.monotonic()
    status, payload = _json("timeout", "POST", f"/api/graphs/{slow}/run")
    spent = time.monotonic() - started
    check(status == 409, f"执行超时应是 409（业务失败），实际 {status}：{payload!r}")
    check(
        spent < 10,
        f"RUN_TIMEOUT 已调成 1 秒，超时应在 1 秒左右就收掉，实际等了 {spent:.1f} 秒"
        "（说明注入没生效或超时没被识别）",
    )
    check(
        isinstance(payload, dict) and payload.get("ok") is False,
        f"超时的失败体应是 {{ok:false,error}}：{payload!r}",
    )
    check(
        "超时" in str(payload.get("error")),
        f"超时的错误文案应写明「超时」：{payload.get('error')!r}",
    )

    detail = _detail("timeout", slow)
    block = _run_block(detail)
    check(
        block["state"] == "timeout",
        f"执行超时应是 state=timeout，实际 {block['state']!r}",
    )
    check(
        block["state"] != "failed",
        "超时与运行期失败必须是两个不同取值（契约：不许靠 error 文案区分）",
    )
    check(
        _is_int(block["timeout_s"]) and block["timeout_s"] > 0,
        f"state=timeout 时 timeout_s 应是正整数（机器可读的秒数，前端不解析文案）："
        f"{block['timeout_s']!r}",
    )
    check(
        block["timeout_s"] == 1,
        f"timeout_s 应取 RUN_TIMEOUT（这里注入的是 1 秒），实际 {block['timeout_s']!r}",
    )
    check(
        detail["status"] == "error",
        f"超时后图状态照旧置 error（现有行为不变），实际 {detail['status']!r}",
    )
    check(
        "超时" in str(detail.get("error")),
        f"graph.error 应写明超时：{detail.get('error')!r}",
    )
    last = detail.get("last_result")
    check(
        isinstance(last, dict) and last.get("ok") is False,
        f"超时也要按现有形状给 last_result（ok:false，不能留 null 或上一次的值）：{last!r}",
    )
    check(
        set(last) == {"ok", "run_id", "duration_ms"},
        f"超时的 last_result 形状要与现有一致，键恰好 {{ok, run_id, duration_ms}}：{sorted(last)}",
    )
    # 注意：超时与 WorkerError 的 last_result 内容都可能带上空值，**类别只能看 state/status**，
    # 所以下面只钉「形状 + ok:false」，不断言 run_id / duration_ms 的具体取值。

    # 同一平台上再跑一张会失败的图：两种取值必须真的不同
    failed = _submit("timeout", _flow("Boom", name="对照 failed 图"))
    check(_graph_ready("timeout", failed)["status"] == "ready", "对照图应先就绪")
    status, payload = _json("timeout", "POST", f"/api/graphs/{failed}/run")
    check(status == 200, f"对照图运行期失败应是 200，实际 {status}：{payload!r}")
    failed_block = _run_block(_detail("timeout", failed))
    check(
        failed_block["state"] == "failed",
        f"运行期异常应是 failed，实际 {failed_block['state']!r}",
    )
    check(
        failed_block["state"] != block["state"],
        f"超时与失败在同一份响应口径里必须可区分：{block['state']!r} vs {failed_block['state']!r}",
    )
    check(
        failed_block["timeout_s"] is None,
        f"同一个平台上的 failed 图，timeout_s 必须是 null（不许把上一次超时的值留下来）："
        f"{failed_block['timeout_s']!r}",
    )


def _timeout_409(name="timeout"):
    """跑一次超时，把 409 响应缓存下来；没有 code 说明实现还没到位（两条用例一起变红）。"""
    if "body" in _TIMEOUT_PROOF:
        return _TIMEOUT_PROOF
    _boot(name, run_timeout=1)
    _require_run_state(name)
    slow = _submit(name, _flow("Sleep", {"seconds": 15.0}, name="code 用例的慢图"))
    check(_graph_ready(name, slow)["status"] == "ready", "慢图应先就绪")
    status, payload = _json(name, "POST", f"/api/graphs/{slow}/run")
    check(
        status == 409 and isinstance(payload, dict),
        f"夹具：执行超时应回 409 JSON，实际 {status} {payload!r}",
    )
    # 这里不再「没有 code 就 skip」：code 已进契约，缺了就是违约（skip 会把缺字段伪装成没到位）。
    _TIMEOUT_PROOF.update({"status": status, "body": payload, "uuid": slow})
    return _TIMEOUT_PROOF


def case_timeout_409_has_code():
    """执行超时的 409 带 code=run_timeout（前端按 code 分类，不解析文案）。"""
    proof = _timeout_409()
    status, body = proof["status"], proof["body"]
    check(status == 409, f"执行超时应是 409，实际 {status}：{body!r}")
    check(
        body.get("code") == "run_timeout",
        f"超时的 409 必须带 code=\"run_timeout\"，实际 {body.get('code')!r}（整体 {body!r}）",
    )
    check(
        body.get("ok") is False and isinstance(body.get("error"), str) and body["error"],
        f"code 是新增字段，{{ok:false,error}} 的现有形状不该变：{body!r}",
    )
    check(
        "超时" in body["error"],
        f"错误文案仍要说明超时（人读的那一份）：{body['error']!r}",
    )


def case_other_409_has_no_code():
    """其它失败体（图处于错误状态 / 图正在初始化 409、图不存在 404）**不许**带 code。"""
    _timeout_409()  # 先确认 code 机制已到位；没到位就一起 skip

    # a) 初始化失败的图：/run 回 409（图处于错误状态）
    broken = _submit("timeout", _flow("没有这个组件", name="初始化失败图"))
    meta = _graph_ready("timeout", broken)
    check(
        meta["status"] == "error",
        f"夹具要让图初始化失败（否则测不到这一类 409）：{meta!r}",
    )
    status, body = _json("timeout", "POST", f"/api/graphs/{broken}/run")
    check(status == 409, f"错误状态的图 /run 应是 409，实际 {status}：{body!r}")
    check(body.get("ok") is False, f"失败体形状不该变（ok:false）：{body!r}")
    check(
        "code" not in body,
        f"只有执行超时才给 code；「图处于错误状态」的 409 不许带 code（否则前端会把"
        f"未就绪/初始化失败都当成超时）：{body!r}",
    )

    # b) 图还在初始化：/init 回 409（图正在初始化）
    # （/run 在初始化中不会 409：_ensure_ready 会等 init 完再跑，所以这类 409 只能从 /init 摸到）
    slow_init = "import time\ntime.sleep(2.5)\n"
    pending = _submit(
        "timeout", _flow("Echo", name="慢初始化图"), plugin_prelude=slow_init
    )
    status, body = _json("timeout", "POST", f"/api/graphs/{pending}/init")
    check(status == 409, f"初始化中的图 /init 应是 409，实际 {status}：{body!r}")
    check(
        "code" not in body,
        f"「图正在初始化」的 409 也不许带 code（409 不等于超时）：{body!r}",
    )
    check(body.get("ok") is False, f"失败体形状不该变（ok:false）：{body!r}")

    # c) 404 的失败体也不许带 code（防止以后「所有错误都加 code」把分类搞糊）
    missing = "11111111-2222-3333-4444-555555555555"
    status, body = _json("timeout", "GET", f"/api/graphs/{missing}")
    check(status == 404, f"不存在的图应是 404，实际 {status}：{body!r}")
    check(
        "code" not in body,
        f"code 只给「执行超时」这一种；404（图不存在）的失败体不许带 code：{body!r}",
    )


def case_null_after_restart():
    """平台重启后，重启前没跑过的图资源仍是 null——不是 0，也不许估算。"""
    _require_run_state()
    uuid = _submit("default", _flow("Echo", name="重启用例图"))
    check(_graph_ready("default", uuid)["status"] == "ready", "图应先就绪")
    status, payload = _json("default", "POST", f"/api/graphs/{uuid}/run")
    check(status == 200 and payload.get("ok") is True, f"先跑成功一轮：{payload!r}")
    check(_run_block(_detail("default", uuid))["state"] == "ended", "跑完应是 ended")

    _restart("default")
    _PROOFS.pop("default", None)
    detail = _detail("default", uuid)
    block = _run_block(detail)
    check(
        block["state"] == "idle",
        f"重启后这一进程还没跑过这张图，state 应回到 idle，实际 {block['state']!r}",
    )
    for key in RUN_DETAIL_KEYS:
        check(
            block[key] is None,
            f"重启后 {key} 必须是 null（不许造 0）：实际 {block[key]!r}",
        )


# ---------------------------------------------------------------------------
# 5. 不回归
# ---------------------------------------------------------------------------

def case_runs_endpoints_unchanged():
    """/runs、/runs/<run_id>、DELETE /runs、/flow 的形状与行为不变（14 条全量在 test_platform_runs）。"""
    _require_run_state()
    uuid = _submit("default", _flow("Echo", name="不回归用例图"))
    check(_graph_ready("default", uuid)["status"] == "ready", "图应先就绪")
    status, payload = _json("default", "POST", f"/api/graphs/{uuid}/run")
    check(status == 200 and payload.get("ok") is True, f"先跑成功一轮：{payload!r}")

    status, listing = _json("default", "GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"/runs 应 200，实际 {status}：{listing!r}")
    check(isinstance(listing, list), f"/runs 成功体仍是裸数组：{listing!r}")
    check(listing, f"刚跑过一轮，/runs 里应有记录：{listing!r}")
    run_id = listing[0]["run_id"]
    check(
        set(listing[0]) == {"run_id", "status", "started_at", "duration_ms", "label"},
        f"/runs 摘要键不该变：{sorted(listing[0])}",
    )
    status, record = _json("default", "GET", f"/api/graphs/{uuid}/runs/{run_id}")
    check(status == 200 and isinstance(record, dict), f"/runs/<id> 仍是裸对象：{status} {record!r}")
    check(record.get("v") == 1, f"记录仍是 v=1：{record.get('v')!r}")
    status, payload = _json("default", "DELETE", f"/api/graphs/{uuid}/runs")
    check(status == 200 and payload == {"ok": True}, f"DELETE /runs 应回 {{ok:true}}：{status} {payload!r}")
    status, flow = _json("default", "GET", f"/api/graphs/{uuid}/flow")
    check(status == 200 and isinstance(flow, dict), f"/flow 仍是裸对象：{status} {flow!r}")
    check(flow.get("name"), f"/flow 应是 flow.json 本体：{flow!r}")


# ---------------------------------------------------------------------------
# 6. 白盒：子进程 stderr 尾部（P2-1）与 delete 的锁顺序（P2-2）
# ---------------------------------------------------------------------------

class _FakeStream:
    """假 stderr 流：可迭代就够了，不涉及线程，结果完全确定。"""

    def __init__(self, lines):
        self._lines = list(lines)

    def __iter__(self):
        return iter(self._lines)


class _FakeProcess:
    """假子进程：只实现 ``Worker._wait`` / ``_kill`` / ``alive`` 用到的那几件事。"""

    def __init__(self, code=1):
        self._code = code
        self.pid = 4242
        self.stdin = None

    def poll(self):
        return self._code

    def kill(self):
        self._code = -9

    def wait(self, timeout=None):
        return self._code


def case_worker_error_carries_stderr_tail():
    """崩溃 / 协议垃圾的文案带最后几行 stderr（有界、已脱敏）；正常事件原样返回。"""
    from wfplatform.worker import Worker, WorkerError, _STDERR_TAIL_LINES, _drain

    tmp = Path(tempfile.mkdtemp(prefix="platform_stderr_"))
    try:
        graph_dir = tmp / "graph"
        workspace = tmp / "workspace"
        worker = Worker(graph_dir, workspace)
        worker._process = _FakeProcess(code=3)

        # 比上限多出几行：最早的必须被挤掉，最后的 traceback 必须留着
        lines = [f"noise {index}" for index in range(_STDERR_TAIL_LINES + 5)]
        source = graph_dir / "flow.json"
        lines.append(f'  File "{source}", line 7, in invoke')
        lines.append("RuntimeError: BOOM-SENTINEL")
        _drain(_FakeStream(line + "\n" for line in lines), worker._stderr_append)

        check(
            len(worker._stderr_tail()) == _STDERR_TAIL_LINES,
            f"stderr 尾部应有界在 {_STDERR_TAIL_LINES} 行，实际 {worker._stderr_tail()!r}",
        )

        # ① 意外退出：退出码之外还要能看到子进程 traceback
        worker._events.put(None)
        exc = expect_raises(
            WorkerError,
            lambda: worker._wait(1.0, "执行"),
            "退出码 3",
            "BOOM-SENTINEL",
        )
        text = str(exc)
        check(
            "noise 0" not in text,
            f"尾部必须有界：最早的几行不该出现在文案里：{text!r}",
        )
        check(
            f"noise {_STDERR_TAIL_LINES + 4}" in text,
            f"最后几行必须带出来：{text!r}",
        )
        check(
            "<graph>" in text and "flow.json" in text,
            f"stderr 也要 scrub：图目录应换成 <graph> 且保留文件名：{text!r}",
        )
        check(
            str(graph_dir) not in text and _ABS_PATH.search(text) is None,
            f"错误文案不许漏宿主机绝对路径：{text!r}",
        )

        # ② 协议垃圾：同样带尾巴，且先收掉子进程
        worker._events.put({"event": "__garbage__"})
        expect_raises(
            WorkerError,
            lambda: worker._wait(1.0, "执行"),
            "无法解析的协议数据",
            "BOOM-SENTINEL",
        )

        # ③ 正常事件不带任何附加物（正常路径不变）
        worker._events.put({"event": "result", "id": 1, "result": {"ok": True}})
        event = worker._wait(1.0, "执行")
        check(
            event == {"event": "result", "id": 1, "result": {"ok": True}},
            f"正常事件必须原样返回：{event!r}",
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class _WatchedLock:
    """可观察的 ``graph.lock``：谁先进、谁在等，测试不用 sleep 赌时序。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._state = threading.Lock()
        self._attempts = 0
        self.entered = threading.Event()  # 第一次拿到锁（run 开跑）
        self.contended = threading.Event()  # 第二次尝试（delete 来等锁）

    def __enter__(self):
        with self._state:
            self._attempts += 1
            count = self._attempts
        if count > 1:
            self.contended.set()
        self._lock.acquire()
        if count == 1:
            self.entered.set()
        return self

    def __exit__(self, *exc):
        self._lock.release()
        return False


class _BlockingWorker:
    """假 worker：``run`` 停在 Event 上，让 delete 真的去等 ``graph.lock``。"""

    pid = 4242

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.stopped = 0

    def begin_run(self):
        pass

    def resources(self):
        return {"cpu_ms": None, "peak_rss_mb": None}

    def run(self):
        self.started.set()
        self.release.wait(30)
        return {"ok": True, "flow": {"run_id": "r1", "duration_ms": 1}}

    def stop(self):
        self.stopped += 1


def case_delete_waits_for_inflight_run():
    """delete 与 run 同锁顺序：等 run 释放图上锁后再删目录/记录，之后的 run 是 404。"""
    import uuid as uuid_mod

    from wfplatform import config as platform_config
    from wfplatform.manager import Manager, NotFound, _Graph
    from wfplatform.store import Store

    tmp = Path(tempfile.mkdtemp(prefix="platform_delete_"))
    saved_runs = platform_config.RUNS_DIR
    platform_config.RUNS_DIR = tmp / "runs"  # 记录目录落到临时目录，不碰产品目录
    worker = None
    threads = []
    try:
        store = Store(graphs_dir=tmp / "graphs", workspace_dir=tmp / "workspace")
        manager = Manager(store=store)
        key = str(uuid_mod.uuid4())
        store.graph_dir(key).mkdir(parents=True)
        (store.graph_dir(key) / "flow.json").write_text("{}", encoding="utf-8")
        store.ensure_workspace(key)
        runs_dir = platform_config.RUNS_DIR / key
        runs_dir.mkdir(parents=True)
        (runs_dir / "r1.json").write_text("{}", encoding="utf-8")

        graph = _Graph(
            {"uuid": key, "name": "删除并发用例", "created_at": "2026-01-01T00:00:00+08:00"}
        )
        graph.status = "ready"
        graph.lock = _WatchedLock()
        worker = _BlockingWorker()
        graph.worker = worker
        manager._graphs[key] = graph

        run_box = {}

        def runner():
            run_box["result"] = manager.run(key)

        run_thread = threading.Thread(target=runner, daemon=True)
        run_thread.start()
        check(graph.lock.entered.wait(10), "run 应拿到 graph.lock")
        check(worker.started.wait(10), "run 应已进入 worker.run()")

        delete_box = {}

        def deleter():
            try:
                delete_box["meta"] = manager.delete(key)
            except BaseException as exc:  # 断言只看「有没有抛」，别吞掉
                delete_box["error"] = exc

        delete_thread = threading.Thread(target=deleter, daemon=True)
        threads = [run_thread, delete_thread]
        delete_thread.start()
        check(
            graph.lock.contended.wait(10),
            "delete 应先去等 graph.lock（与 run 串行），而不是直接动目录",
        )

        # delete 卡在 graph.lock 上：目录、记录、表项都还在，也还没动子进程
        check(
            (store.graph_dir(key) / "flow.json").is_file(),
            "run 还没结束，delete 不许先删图目录",
        )
        check(runs_dir.is_dir(), "run 还没结束，delete 不许先删运行记录")
        check(manager.get(key)["uuid"] == key, "等锁期间图应仍在表里")
        check(worker.stopped == 0, "run 还没结束，delete 不许先 stop 子进程")

        worker.release.set()
        run_thread.join(10)
        delete_thread.join(10)
        check(not run_thread.is_alive(), "run 应已返回")
        check(not delete_thread.is_alive(), "delete 应在 run 之后完成")
        check(
            run_box.get("result", {}).get("ok") is True,
            f"进行中的 run 应正常跑完（不被 delete 打断）：{run_box!r}",
        )
        check("error" not in delete_box, f"delete 不该失败：{delete_box!r}")
        check(worker.stopped == 1, f"delete 应只停一次子进程，实际 {worker.stopped}")
        check(not store.graph_dir(key).exists(), "图目录应被删掉")
        check(not runs_dir.exists(), "运行记录目录应被删掉")
        check(key not in manager._graphs, "记录应从表里摘掉")
        check(
            "uuid" in delete_box.get("meta", {}),
            f"delete 应回被删图的 meta：{delete_box!r}",
        )
        # 之后的请求：图已不存在（接口层是 404）
        expect_raises(NotFound, lambda: manager.run(key), "图不存在")
        expect_raises(NotFound, lambda: manager.get(key), "图不存在")
    finally:
        if worker is not None:
            worker.release.set()
        for thread in threads:
            thread.join(10)
        platform_config.RUNS_DIR = saved_runs
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 7. 红线
# ---------------------------------------------------------------------------

def _git(*args):
    done = subprocess.run(
        ["git", *args],
        cwd=str(PLATFORM_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.returncode, done.stdout, done.stderr


_MIXED_NOTE = "数据在 D:\\数据\\raw.csv 里"


def _path_flow(name="脱敏用例图"):
    """flow.json 里故意写满宿主机绝对路径：env、节点 config 各一处（含一条混合文本）。"""
    return {
        "name": name,
        "env": {
            "MODE": "daily",
            "DATA_DIR": "D:\\数据\\raw.csv",
            "PLUGIN_HOME": "C:\\Users\\zh\\proj\\plugins",
            "DATA_NOTE": _MIXED_NOTE,
        },
        "nodes": [
            {
                "id": "n1",
                "plugin": "rs1",
                "component": "PathNode",
                "config": {"path": "D:\\数据\\raw.csv", "seconds": 0.25},
                "inputs": {},
            },
            {
                "id": "n2",
                "plugin": "rs1",
                "component": "Echo",
                "config": {},
                "inputs": {},
            },
        ],
    }


def _leaks(value, home=None):
    """递归收集响应里像宿主机绝对路径的字符串。"""
    found = []

    def walk(item):
        if isinstance(item, dict):
            for child in item.values():
                walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)
        elif isinstance(item, str):
            if _ABS_PATH.search(item) or (home and home and home in item):
                found.append(item)

    walk(value)
    return found


def case_flow_readout_scrubbed():
    """GET /flow：flow.json 里的宿主机绝对路径（env、节点 config）读出来必须已脱敏。"""
    _require_run_state()
    uploaded = _path_flow()
    uuid = _submit("default", uploaded)
    status, flow = _json("default", "GET", f"/api/graphs/{uuid}/flow")
    check(status == 200, f"GET /flow 应 200，实际 {status}：{flow!r}")
    leaks = _leaks(flow, str(Path.home()))
    check(
        not leaks,
        f"读出口必须 scrub()：/flow 里还有宿主机绝对路径 {leaks[:3]!r}"
        f"（env 与节点 config 都要换，不只顶层）",
    )
    dumped = json.dumps(flow, ensure_ascii=False)
    for marker in (
        "D:\\数据\\raw.csv",
        "C:\\Users\\zh\\proj\\plugins",
        "C:\\Users\\zh",
    ):
        check(
            marker not in dumped,
            f"路径原文不该出现在 /flow 响应里：{marker!r}",
        )


def case_flow_structure_unchanged():
    """脱敏只换字符串片段：/flow 的键集、节点、env 键名与非路径内容都不许变。"""
    _require_run_state()
    uploaded = _path_flow("结构不变用例图")
    uuid = _submit("default", uploaded)
    status, flow = _json("default", "GET", f"/api/graphs/{uuid}/flow")
    check(status == 200, f"GET /flow 应 200，实际 {status}：{flow!r}")

    check(
        set(flow) == set(uploaded),
        f"顶层键不该变：多了 {sorted(set(flow) - set(uploaded))}、"
        f"少了 {sorted(set(uploaded) - set(flow))}",
    )
    check(flow.get("name") == uploaded["name"], f"无路径的字符串要原样：{flow.get('name')!r}")
    got_ids = [item.get("id") for item in flow.get("nodes") or []]
    want_ids = [item.get("id") for item in uploaded["nodes"]]
    check(got_ids == want_ids, f"节点数/顺序不该变：{got_ids} != {want_ids}")
    for got, want in zip(flow["nodes"], uploaded["nodes"]):
        check(
            set(got) == set(want),
            f"节点 {want['id']} 的键不许变（脱敏不许吃掉字段）：{sorted(got)}",
        )
        check(
            set(got.get("config") or {}) == set(want.get("config") or {}),
            f"节点 {want['id']} 的 config 键名不许变：{sorted(got.get('config') or {})}",
        )
    check(
        set(flow.get("env") or {}) == set(uploaded["env"]),
        f"env 键名不许变：{sorted(flow.get('env') or {})}",
    )
    check(
        (flow.get("env") or {}).get("MODE") == "daily",
        f"没有路径的值要原样：MODE={(flow.get('env') or {}).get('MODE')!r}",
    )
    note = (flow.get("env") or {}).get("DATA_NOTE")
    check(isinstance(note, str), f"DATA_NOTE 不该被丢掉：{note!r}")
    check(
        "数据在" in note and "里" in note,
        f"脱敏只换路径片段，不许把整条字符串吞成占位符：{note!r}"
        f"（原文 {_MIXED_NOTE!r}）",
    )
    check(
        "raw.csv" not in note,
        f"路径本身（含文件名）要换掉：{note!r}",
    )
    path_value = (flow["nodes"][0].get("config") or {}).get("path")
    check(
        isinstance(path_value, str) and "<" in path_value and ">" in path_value,
        f"节点 config 的路径要换成占位符（如 <path>）：{path_value!r}",
    )
    check(
        (flow["nodes"][0].get("config") or {}).get("seconds") == 0.25,
        f"非字符串的值不许动：seconds={(flow['nodes'][0].get('config') or {}).get('seconds')!r}",
    )


def case_engine_and_hooks_untouched():
    """红线（历史事实）：方案 A 那一批里 engine/ 与 hooks/ 零改动；当前 iceengine/ 也不许有未提交改动。

    比的是固定区间 ``6247704..cc3189a``，**不是**「以后谁也不许碰 hooks」——
    ``hooks/run_log`` 是产品代码，后续批次改它是正常的。区间内早于改名，路径仍是 engine/。
    """
    for endpoint in (BASE_COMMIT, BATCH_COMMIT):
        code, _, err = _git("cat-file", "-e", f"{endpoint}^{{commit}}")
        check(
            code == 0,
            f"区间端点 {endpoint} 必须在历史里（方案 A 的基线与合并点都已冻结）；"
            f"git 说：{err.strip()[:200]}",
        )
    batch = f"{BASE_COMMIT}..{BATCH_COMMIT}"
    code, out, err = _git("diff", "--name-only", batch)
    check(code == 0, f"git diff 失败：{err.strip()[:300]}")
    changed = [line.strip() for line in out.splitlines() if line.strip()]
    bad = [path for path in changed if path.startswith(("engine/", "hooks/"))]
    check(
        not bad,
        f"方案 A 批次的红线：{batch} 里 engine/ 与 hooks/ 必须零改动（历史事实），"
        f"实际出现：{bad}",
    )
    code, out, err = _git("status", "--porcelain", "--", "iceengine", "hooks")
    check(code == 0, f"git status 失败：{err.strip()[:300]}")
    dirty = [line.strip() for line in out.splitlines() if line.strip()]
    check(
        not dirty,
        f"合并态里 iceengine/ 与 hooks/ 不许有未提交改动（红线）：{dirty}",
    )


def case_platform_does_not_import_hooks():
    """红线：wfplatform 不 import hooks（两边只共享接口契约）。"""
    package = PLATFORM_ROOT / "wfplatform"
    files = sorted(package.rglob("*.py"))
    check(files, "wfplatform 下应有 .py")
    pattern = re.compile(r"^\s*(?:from|import)\s+hooks\b", re.MULTILINE)
    for path in files:
        text = path.read_text(encoding="utf-8")
        check(
            pattern.search(text) is None,
            f"{path.relative_to(PLATFORM_ROOT).as_posix()} 里出现了 import hooks（红线）",
        )


CASES = [
    ("详情多出 run：七键齐全（含 timeout_s），现有字段不变", case_detail_has_run_block),
    ("没跑过：state=idle，六个细节全 null（含 timeout_s）", case_idle_before_any_run),
    ("跑的过程中：running + elapsed_ms 递增 + pid/cpu/内存有值", case_running_state_and_resources),
    ("跑成功：ended，last_result 形状不变", case_ended_state_detail),
    ("跑失败：failed（与超时区分）", case_failed_state),
    ("执行超时：state=timeout 且与 failed 不同取值", case_timeout_distinct_from_failed),
    ("超时的 409 带 code=run_timeout", case_timeout_409_has_code),
    ("其它失败体不许带 code：错误状态 / 正在初始化 409、图不存在 404", case_other_409_has_no_code),
    ("平台重启后：资源回 null 而不是 0", case_null_after_restart),
    ("/runs、/runs/<id>、DELETE、/flow 不回归", case_runs_endpoints_unchanged),
    ("白盒：崩溃/协议异常的错误文案带 stderr 尾部（有界、已脱敏）", case_worker_error_carries_stderr_tail),
    ("白盒：delete 等 run 释放 graph.lock 后再删，删完 run 是 404", case_delete_waits_for_inflight_run),
    ("GET /flow 读出口脱敏（env 与节点 config 都要换）", case_flow_readout_scrubbed),
    ("GET /flow 脱敏后结构不变（键/节点/非路径内容）", case_flow_structure_unchanged),
    ("红线：历史批次零改动 + 当前 iceengine/hooks 无脏改动", case_engine_and_hooks_untouched),
    ("红线：wfplatform 不 import hooks", case_platform_does_not_import_hooks),
]


def main():
    try:
        return run_cases("platform_runstate", CASES)
    finally:
        for name in list(_SERVERS):
            _stop(name)


if __name__ == "__main__":
    sys.exit(main())
