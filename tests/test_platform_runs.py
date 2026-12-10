"""运行平台侧「运行记录」接口与保留策略的契约测试（提案 §3 + docs/CONTRACT.md §10）。

只按契约写，不按 platform 当前实现写：接口形状、错误口径、读出口脱敏、保留（90 天 /
最多 5000 份）都按契约断言；实现不符就红，不再把缺失当 SKIP。

本插件最终口径（外部约定，别按 Studio 那套写）：
- 一次运行一个文件 ``<RUNS_DIR>/<run_id>.json``，内容是一条 §10 记录；
- ``GET    /api/graphs/<uuid>/runs?limit=50&before=<run_id>``  200 + **裸数组**（新到旧）
- ``GET    /api/graphs/<uuid>/runs/<run_id>``                   200 + **裸对象**
- ``DELETE /api/graphs/<uuid>/runs``                            200 + ``{"ok": true}``
- ``GET    /api/graphs/<uuid>/flow``                            200 + **裸对象** = flow.json
- 未知 run_id / 图不存在 → 404 + ``{"ok": false, "error": ...}``
- 目录不存在 = 空数组；坏 JSON 文件跳过继续；不认识的 ``v`` 原样返回；
- 读出口必须``scrub()``：响应里不许出现宿主机绝对路径。

记录文件位置：契约只说 ``<run_log_dir>/<run_id>.json``，没说 run_log_dir 是不是每图一个。
本套件按 **每图一个目录** ``<DATA_DIR>/runs/<图 uuid>/<run_id>.json`` 断言：否则
``GET /api/graphs/<uuid>/runs`` 无法按图过滤、删图也没法连带删记录（任务里的
「删除图后日志文件消失」要求如此）。实现若选了平铺目录，这些用例会红并点名这一条。

直接运行：python tests/test_platform_runs.py

验收用：WF_TEST_PLATFORM_ROOT=<目录> 可以用一份 staging 平台（默认跑仓库里的
wfplatform），用来确认这些用例真的咬得住错误。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _entry in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from _harness import (
    check,
    free_port,
    plugin_source,
    port_open,
    run_cases,
    wait_until,
    write_zip,
)

RUNS_SUBDIR = "runs"  # 提案 §3：RUNS_DIR = DATA_DIR / "runs"，一图一目录、一 run 一文件
PLATFORM_ROOT = Path(os.environ.get("WF_TEST_PLATFORM_ROOT") or ROOT)
LIST_KEYS = {"run_id", "status", "started_at", "duration_ms", "label"}
RECORD_KEYS = {
    "v",
    "run_id",
    "status",
    "started_at",
    "duration_ms",
    "label",
    "source",
    "input",
    "output",
    "errors",
    "error",
    "truncated",
}
RETENTION_DAYS = 90
RETENTION_MAX = 5000

_ABS_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|^\\\\|(?<!:)//|~[\\/])")
_STATE = {}


# ---------------------------------------------------------------------------
# 平台实例（子进程 + 临时 DATA_DIR）：起一次，用例之间只清日志目录
# ---------------------------------------------------------------------------

def _platform():
    if "proc" in _STATE:
        return _STATE
    tmp = Path(tempfile.mkdtemp(prefix="platform_runs_"))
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
    env["PYTHONPATH"] = str(PLATFORM_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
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
    _STATE.update(
        {
            "proc": proc,
            "handle": handle,
            "port": port,
            "tmp": tmp,
            "data": data,
            "log": log_path,
        }
    )
    if not wait_until(lambda: port_open(port), 30):
        text = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        _stop()
        raise AssertionError(f"平台没在 30 秒内监听 {port}；进程输出：{text!r}")
    return _STATE


def _stop():
    proc = _STATE.get("proc")
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    handle = _STATE.get("handle")
    if handle is not None:
        handle.close()
    tmp = _STATE.get("tmp")
    if tmp is not None:
        shutil.rmtree(tmp, ignore_errors=True)
    _STATE.clear()


def _request(method, path, body=None, content_type=None, timeout=60.0):
    state = _platform()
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
        raw = response.read().decode("utf-8", errors="replace")
        return response.status, raw
    finally:
        connection.close()


def _json(method, path, body=None, content_type=None):
    status, raw = _request(method, path, body, content_type)
    try:
        return status, json.loads(raw)
    except ValueError:
        raise AssertionError(f"{method} {path} 的响应不是 JSON：{raw[:400]!r}") from None


# ---------------------------------------------------------------------------
# 图：提交一个小包（flow.json + 包内插件），只为了有 UUID 可挂日志
# ---------------------------------------------------------------------------

_FLOW = {
    "name": "运行记录用例",
    "nodes": [
        {
            "id": "n1",
            "plugin": "rp1",
            "component": "Echo",
            "config": {},
            "inputs": {},
        }
    ],
}


def _graph_zip(directory):
    source = plugin_source(
        "rp1",
        class_name="Echo",
        output_schema='{"value": {"type": "num"}}',
        invoke_body='return {"value": "hello"}',
    )
    path = write_zip(
        directory,
        "graph.zip",
        {
            "flow.json": json.dumps(_FLOW, ensure_ascii=False),
            "plugins/rp1/__init__.py": "",
            "plugins/rp1/components.py": source,
            "plugins/rp1/types.py": 'TYPES = {"num": "数字"}\n',
        },
    )
    return path.read_bytes()


def _graph():
    """提交一张图并返回 UUID；同一个用例文件里复用（起子进程慢）。"""
    if "graph" in _STATE:
        return _STATE["graph"]
    state = _platform()
    tmp = state["tmp"]
    status, payload = _json(
        "POST", "/api/graphs", body=_graph_zip(tmp), content_type="application/zip"
    )
    check(status == 201, f"提交图包应 201，实际 {status}：{payload!r}")
    check(
        isinstance(payload, dict) and payload.get("uuid"),
        f"提交图包应回 uuid：{payload!r}",
    )
    _STATE["graph"] = payload["uuid"]
    return _STATE["graph"]


def _graph_ready(uuid, timeout=90.0):
    """等到图不再是 pending/initializing，返回 meta。"""
    deadline = wait_until(
        lambda: _json("GET", f"/api/graphs/{uuid}")[1].get("status")
        not in ("pending", "initializing"),
        timeout,
    )
    status, meta = _json("GET", f"/api/graphs/{uuid}")
    check(deadline, f"图 {uuid} 在 {timeout} 秒内没初始化完：{meta!r}")
    return meta


# ---------------------------------------------------------------------------
# 运行记录夹具
# ---------------------------------------------------------------------------

def _runs_dir(uuid):
    """运行记录目录：<DATA_DIR>/runs/<图 uuid>/（一图一目录，见文件头）。"""
    return _platform()["data"] / RUNS_SUBDIR / str(uuid)


def _clear_runs(uuid):
    directory = _runs_dir(uuid)
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _iso(moment):
    return moment.isoformat(timespec="milliseconds")


def _record(run_id, started_at, status="ok", **extra):
    record = {
        "v": 1,
        "run_id": run_id,
        "status": status,
        "started_at": started_at,
        "duration_ms": 12.5,
        "label": f"标签-{run_id}",
        "source": None,
        "input": {"env": {}},
        "output": {},
        "errors": {},
        "error": None,
        "truncated": False,
    }
    record.update(extra)
    return record


def _put(record, directory):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{record['run_id']}.json"
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return path


def _runs_api():
    """/runs 已交付（wfplatform/routes.py 的 GET /api/graphs/{graph_uuid}/runs），这里只准备一张图。"""
    return _graph()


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


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------

def case_list_bare_array_and_order():
    """GET /runs：200 + 裸数组、摘要字段齐全、新到旧。"""
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    moments = [
        datetime.now().astimezone() - timedelta(hours=2),
        datetime.now().astimezone() - timedelta(hours=1),
        datetime.now().astimezone(),
    ]
    ids = ["20260101-100000-aaaa", "20260101-110000-bbbb", "20260101-120000-cccc"]
    for run_id, moment in zip(ids, moments):
        _put(_record(run_id, _iso(moment)), directory)

    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"列表接口应 200，实际 {status}：{payload!r}")
    check(
        isinstance(payload, list),
        f"成功体是裸数组（平台口径，不是 Studio 的 {{ok:true,runs:[]}}）："
        f"{type(payload).__name__} {str(payload)[:200]}",
    )
    check(
        [item.get("run_id") for item in payload] == list(reversed(ids)),
        f"列表应新到旧：{ [item.get('run_id') for item in payload] }",
    )
    for item in payload:
        check(isinstance(item, dict), f"数组元素应是对象：{item!r}")
        check(
            set(item) == LIST_KEYS,
            f"摘要应恰好 {sorted(LIST_KEYS)}，实际 {sorted(item)}",
        )
        check(item["status"] in ("ok", "failed"), f"status 取值：{item['status']!r}")
        check(
            isinstance(item["duration_ms"], (int, float)),
            f"duration_ms 应是数字：{item['duration_ms']!r}",
        )


def case_list_limit_and_before():
    """?limit= 只回最新 N 条；?before=<run_id> 只回更旧的那些。"""
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    base = datetime.now().astimezone()
    ids = [f"20260102-{index:02d}0000-{index:04d}" for index in range(1, 5)]
    for offset, run_id in enumerate(ids):
        _put(_record(run_id, _iso(base - timedelta(hours=10 - offset))), directory)

    status, payload = _json("GET", f"/api/graphs/{uuid}/runs?limit=2")
    check(status == 200, f"limit=2 应 200，实际 {status}：{payload!r}")
    check(isinstance(payload, list), f"limit=2 的成功体仍是裸数组：{payload!r}")
    check(
        [item["run_id"] for item in payload] == list(reversed(ids))[:2],
        f"limit=2 应取最新两条：{[item['run_id'] for item in payload]}",
    )

    pivot = ids[2]  # 第三新：比它更旧的是 ids[1]、ids[0]
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs?before={pivot}")
    check(status == 200, f"before= 应 200，实际 {status}：{payload!r}")
    check(isinstance(payload, list), f"before= 的成功体仍是裸数组：{payload!r}")
    got = [item["run_id"] for item in payload]
    expected = [ids[1], ids[0]]
    check(got == expected, f"before={pivot} 应只回比它更旧的新到旧 {expected}，实际 {got}")


def case_list_empty_when_dir_missing():
    """运行目录不存在 = 空数组，不是错误。"""
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    shutil.rmtree(directory)
    check(not directory.exists(), "夹具应把运行目录删掉")
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"目录不存在时列表应 200（不是 404/500），实际 {status}：{payload!r}")
    check(payload == [], f"目录不存在时应回空数组，实际 {payload!r}")


def case_detail_bare_object():
    """GET /runs/<run_id>：200 + 裸对象，字段与 §10 记录逐字一致。"""
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    record = _record(
        "20260103-090000-dddd",
        _iso(datetime.now().astimezone()),
        output={"n1": {"value": "'hello'"}},
        input={"env": {"MODE": "daily"}},
    )
    _put(record, directory)
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs/{record['run_id']}")
    check(status == 200, f"详情应 200，实际 {status}：{payload!r}")
    check(isinstance(payload, dict), f"成功体是裸对象（不是 {{ok:true,run:...}}）：{payload!r}")
    check(
        set(payload) == RECORD_KEYS,
        f"详情应是 §10 记录的键集合，缺 {sorted(RECORD_KEYS - set(payload))}、"
        f"多 {sorted(set(payload) - RECORD_KEYS)}",
    )
    check(payload == record, f"详情应原样回记录：{payload!r} != {record!r}")


def case_unknown_run_id_404():
    """未知 run_id → 404 + {"ok": false, "error": ...}（单数字段，不是 errors 数组）。"""
    uuid = _runs_api()
    _clear_runs(uuid)
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs/20200101-000000-zzzz")
    check(status == 404, f"未知 run_id 应 404，实际 {status}：{payload!r}")
    check(isinstance(payload, dict), f"失败体应是对象：{payload!r}")
    check(payload.get("ok") is False, f"失败体 ok 应为 false：{payload!r}")
    check(
        isinstance(payload.get("error"), str) and payload["error"],
        f"失败体应有 error 单数字段：{payload!r}",
    )
    check(
        "errors" not in payload,
        f"平台口径的失败体是单数字段 error，不该出现 errors 数组：{payload!r}",
    )


def case_unknown_graph_404():
    """图不存在 → 404 + ok:false。"""
    _runs_api()
    missing = "11111111-2222-3333-4444-555555555555"
    for path in (f"/api/graphs/{missing}/runs", f"/api/graphs/{missing}/runs/abc"):
        status, payload = _json("GET", path)
        check(status == 404, f"{path} 应 404，实际 {status}：{payload!r}")
        check(
            isinstance(payload, dict) and payload.get("ok") is False,
            f"{path} 的失败体应是 {{ok:false,...}}：{payload!r}",
        )


def case_bad_file_skipped():
    """单个文件的 JSON 坏了：跳过继续，别整页 500。"""
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    base = datetime.now().astimezone()
    good = ["20260104-100000-eeee", "20260104-110000-ffff"]
    for offset, run_id in enumerate(good):
        _put(_record(run_id, _iso(base - timedelta(hours=2 - offset))), directory)
    (directory / "20260104-120000-broken.json").write_text(
        '{"v": 1, "run_id": ', encoding="utf-8"
    )
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"有坏文件时列表应 200（跳过它），实际 {status}：{payload!r}")
    check(isinstance(payload, list), f"列表成功体是裸数组：{payload!r}")
    check(
        sorted(item["run_id"] for item in payload) == sorted(good),
        f"坏文件应被跳过、好文件照回：{[item.get('run_id') for item in payload]}",
    )
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs/{good[0]}")
    check(status == 200, f"坏文件不影响其它记录的详情：{status} {payload!r}")


def case_bad_records_not_delivered():
    """§3 交付口径：字段读不出来的记录整条跳过、不下发；``v > 1`` 与 ``truncated`` 照发。

    坏记录指「缺 run_id / run_id 为空 / started_at 解析不了」——列表里会变成前端的
    ``null`` 行 key 或排不了序，所以不交。``v: 2`` 是版本更高、``truncated: true`` 是
    预览被截断，两者都不是坏记录，必须照发（别把过滤写宽）。
    """
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    base = datetime.now().astimezone()

    # 3/4/5：正常、v=2、截断——三条都必须下发，按 started_at 新到旧排
    good_ids = [
        "20260106-100000-hhhh",  # 截断
        "20260106-110000-iiii",  # v=2
        "20260106-120000-jjjj",  # 正常
    ]
    _put(
        _record(
            good_ids[0],
            _iso(base - timedelta(hours=3)),
            truncated=True,
            output={"n1": "<过长，已省略>"},
        ),
        directory,
    )
    _put(_record(good_ids[1], _iso(base - timedelta(hours=2)), v=2), directory)
    _put(_record(good_ids[2], _iso(base - timedelta(hours=1))), directory)

    # 1：缺 run_id（键没写 / 写成空串），各一条；文件名仍要有，靠 label 定位
    no_key = _record("placeholder", _iso(base))
    no_key.pop("run_id")
    no_key["label"] = "探针-缺-run_id"
    (directory / "20260106-130000-noid.json").write_text(
        json.dumps(no_key, ensure_ascii=False), encoding="utf-8"
    )
    empty_id = _record("", _iso(base - timedelta(minutes=30)))
    empty_id["label"] = "探针-空-run_id"
    (directory / "20260106-133000-empty.json").write_text(
        json.dumps(empty_id, ensure_ascii=False), encoding="utf-8"
    )

    # 2：started_at 不可解析
    bad_time = _record("20260106-140000-ktime", "badtime")
    bad_time["label"] = "探针-坏时间"
    _put(bad_time, directory)

    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"有坏记录时列表应 200（整条跳过），实际 {status}：{payload!r}")
    check(isinstance(payload, list), f"列表成功体是裸数组：{payload!r}")
    delivered = [item.get("run_id") for item in payload]
    check(
        delivered == list(reversed(good_ids)),
        f"只下发正常/v=2/截断三条且新到旧，实际 {delivered}",
    )
    check(
        all(isinstance(item.get("run_id"), str) and item["run_id"] for item in payload),
        f"列表里不许出现 null/空 run_id 的行：{[item.get('run_id') for item in payload]}",
    )
    labels = [item.get("label") for item in payload]
    for marker in ("探针-缺-run_id", "探针-空-run_id", "探针-坏时间"):
        check(marker not in labels, f"读不出来的记录不该下发，但列表里有 {marker!r}：{labels}")
    check(
        len(payload) == len(good_ids),
        f"应恰好下发 {len(good_ids)} 条（坏记录一条都不占位），实际 {len(payload)} 条："
        f"{[item.get('run_id') for item in payload]}",
    )

    # 详情口径同步：缺字段的记录按 404 处理，不是 200 + null
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs/{bad_time['run_id']}")
    check(
        status == 404,
        f"坏 started_at 的 run_id 详情应 404（与列表同口径），实际 {status}：{payload!r}",
    )


def case_unknown_version_returned():
    """不认识的 v：原样返回，不崩、不 500、不改写。"""
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    record = _record(
        "20260105-100000-gggg",
        _iso(datetime.now().astimezone()),
        v=2,
    )
    _put(record, directory)
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs/{record['run_id']}")
    check(status == 200, f"v=2 的记录详情应 200，实际 {status}：{payload!r}")
    check(
        isinstance(payload, dict) and payload.get("v") == 2,
        f"不认识的 v 应原样返回 v=2：{payload!r}",
    )
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"列表遇到 v=2 应 200，实际 {status}：{payload!r}")
    check(isinstance(payload, list), f"列表成功体是裸数组：{payload!r}")


def case_readout_scrubbed():
    """读出口脱敏：详情与列表的响应里不许出现宿主机绝对路径。"""
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    home = str(Path.home())
    marker = str(directory / "leak-probe")
    record = _record(
        "20260106-100000-hhhh",
        _iso(datetime.now().astimezone()),
        label=f"日报 {marker}",
        source=f"{marker}/flow.json",
        input={"env": {"workspace": marker, "MODE": "daily"}},
        output={"n1": {"value": f"'在 {marker}'"}},
    )
    _put(record, directory)

    status, detail = _json("GET", f"/api/graphs/{uuid}/runs/{record['run_id']}")
    check(status == 200, f"详情应 200，实际 {status}：{detail!r}")
    leaks = _leaks(detail, home)
    check(
        not leaks,
        f"读出口必须 scrub()：详情里出现了宿主机绝对路径 {leaks[:3]!r}",
    )
    check(
        isinstance(detail, dict) and set(detail) == RECORD_KEYS,
        f"脱敏不该丢字段（形状仍是 §10）：{sorted(detail) if isinstance(detail, dict) else detail!r}",
    )
    env = (detail.get("input") or {}).get("env") or {}
    check("workspace" in env, f"脱敏是换值不删键：input.env 里应保留 workspace：{sorted(env)}")
    check(
        env["workspace"] != marker and env["workspace"] != "",
        f"input.env.workspace 应换成占位符（如 <path>），实际 {env['workspace']!r}",
    )
    check(
        env.get("MODE") == "daily",
        f"非路径的值不该被改：MODE={env.get('MODE')!r}",
    )

    status, listing = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"列表应 200，实际 {status}：{listing!r}")
    leaks = _leaks(listing, home)
    check(
        not leaks,
        f"列表摘要同样要脱敏（label 里的路径也要换掉）：{leaks[:3]!r}",
    )
    item = [entry for entry in listing if entry.get("run_id") == record["run_id"]]
    check(item, f"列表里应有这条记录：{listing!r}")
    check(
        marker not in str(item[0].get("label")),
        f"列表 label 里的绝对路径应被替换：{item[0].get('label')!r}",
    )


def case_delete_clears_runs():
    """DELETE /runs：200 + {"ok": true}，之后列表为空、文件不再回。"""
    uuid = _runs_api()
    directory = _clear_runs(uuid)
    for offset in range(2):
        run_id = f"20260107-1{offset}0000-iiii"
        _put(_record(run_id, _iso(datetime.now().astimezone())), directory)

    status, payload = _json("DELETE", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"清空应 200，实际 {status}：{payload!r}")
    check(payload == {"ok": True}, f"清空的成功体应是 {{'ok': true}}：{payload!r}")
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"清空后列表应 200，实际 {status}：{payload!r}")
    check(payload == [], f"清空后列表应为空数组，实际 {payload!r}")
    left = sorted(entry.name for entry in directory.iterdir()) if directory.is_dir() else []
    check(left == [], f"清空后目录里不该还剩记录文件：{left}")


def case_flow_endpoint():
    """GET /flow：200 + 裸对象 = flow.json 本体。"""
    uuid = _runs_api()
    status, payload = _json("GET", f"/api/graphs/{uuid}/flow")
    check(status == 200, f"GET /flow 应 200，实际 {status}：{payload!r}")
    check(isinstance(payload, dict), f"flow 成功体是裸对象：{payload!r}")
    check(
        payload.get("name") == _FLOW["name"],
        f"flow 应是 flow.json 本体（name 对不上）：{payload.get('name')!r}",
    )
    check(
        [item.get("id") for item in payload.get("nodes") or []] == ["n1"],
        f"flow.nodes 应与上传的一致：{payload.get('nodes')!r}",
    )


def case_graph_delete_removes_runs():
    """删图：该图的运行记录文件跟着消失，接口回 404。"""
    _runs_api()
    tmp = _platform()["tmp"]
    status, payload = _json(
        "POST", "/api/graphs", body=_graph_zip(tmp), content_type="application/zip"
    )
    check(status == 201, f"再提交一张图应 201，实际 {status}：{payload!r}")
    uuid = payload["uuid"]
    directory = _runs_dir(uuid)
    directory.mkdir(parents=True, exist_ok=True)
    _put(_record("20260108-100000-jjjj", _iso(datetime.now().astimezone())), directory)
    probe = directory / "20260108-100000-jjjj.json"
    check(probe.is_file(), "夹具应先写出一条记录")

    status, payload = _json("DELETE", f"/api/graphs/{uuid}")
    check(status == 200, f"删图应 200，实际 {status}：{payload!r}")
    check(
        not probe.exists(),
        f"删图应连带删掉 <uuid>.jsonl/记录文件：{probe} 还在",
    )
    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 404, f"删图后查运行记录应 404，实际 {status}：{payload!r}")


def case_retention_days_and_files():
    """保留：删掉超 90 天的整份文件，并按份数只留最近 5000 份。"""
    uuid = _runs_api()
    meta = _graph_ready(uuid)
    check(
        meta["status"] == "ready",
        f"图应初始化成功（worker 要能挂上 run_log 钩子）：{meta!r}",
    )

    directory = _clear_runs(uuid)
    now = datetime.now().astimezone()
    old_ids = ["20260109-000000-old1", "20260109-000000-old2"]
    for run_id in old_ids:
        _put(
            _record(run_id, _iso(now - timedelta(days=RETENTION_DAYS + 1))),
            directory,
        )
    # 铺到超过上限 50 份：这样「按份数截断」必须真的删文件，而不是刚好卡在上限
    filler = RETENTION_MAX + 50
    recent_ids = [f"20260110-{index:06d}-cccc" for index in range(filler)]
    for index, run_id in enumerate(recent_ids):
        _put(_record(run_id, _iso(now - timedelta(minutes=filler - index))), directory)
    check(
        len(list(directory.glob("*.json"))) == filler + len(old_ids),
        f"夹具应铺 {filler + len(old_ids)} 份记录，"
        f"实际 {len(list(directory.glob('*.json')))}",
    )

    before_run = {entry.name for entry in directory.glob("*.json")}
    status, payload = _json("POST", f"/api/graphs/{uuid}/run")
    check(status == 200, f"触发一次运行应 200，实际 {status}：{payload!r}")
    check(payload.get("ok") is True, f"这次运行应成功：{payload!r}")
    appeared = sorted(
        entry.name for entry in directory.glob("*.json") if entry.name not in before_run
    )
    check(
        len(appeared) == 1,
        f"这次运行应新写出恰好一份记录（<run_id>.json），实际多了 {appeared}",
    )
    record_path = directory / appeared[0]
    run_id = record_path.stem
    written = json.loads(record_path.read_text(encoding="utf-8"))
    check(
        written.get("run_id") == run_id,
        f"文件名应是 run_id（<run_id>.json），实际 {appeared[0]!r} / "
        f"record.run_id={written.get('run_id')!r}",
    )
    check(
        written.get("status") == "ok",
        f"这次运行成功，记录里 status 应是 ok：{written.get('status')!r}",
    )

    files = sorted(entry.name for entry in directory.glob("*.json"))
    check(
        not any(name.startswith(old_id) for name in files for old_id in old_ids),
        f"超 {RETENTION_DAYS} 天的记录文件应被删掉：还在 {[n for n in files if 'old' in n]}",
    )
    check(
        len(files) == RETENTION_MAX,
        f"应只留最近 {RETENTION_MAX} 份，实际 {len(files)} 份",
    )
    check(
        f"{run_id}.json" in files,
        f"刚写出的那份必须在（最新的不能删）：{run_id}.json 不在 {files[:2]}…",
    )
    # 5000 上限 + 51 份超量（50 份铺的 + 1 份刚写的）→ 最旧的 51 份必须没
    expected_drop = recent_ids[: filler + 1 - RETENTION_MAX]
    check(
        len(expected_drop) == 51,
        f"夹具算错了：应恰好超量 51 份，实际 {len(expected_drop)}",
    )
    still_there = [run_id for run_id in expected_drop if f"{run_id}.json" in files]
    check(
        not still_there,
        f"按份数截断应删掉最旧的 {len(expected_drop)} 份，还留着 {still_there[:3]}",
    )
    boundary = recent_ids[len(expected_drop)]
    check(
        f"{boundary}.json" in files,
        f"边界那份（第 {len(expected_drop) + 1} 旧）应保留：{boundary}.json 不在",
    )


def case_reader_does_not_import_writer():
    """§10：读取方不 import 写者（hooks/run_log 只能按路径用）。"""
    package = PLATFORM_ROOT / "wfplatform"
    files = sorted(package.rglob("*.py"))
    check(files, "wfplatform 下应有 .py")
    for path in files:
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(PLATFORM_ROOT).as_posix()
        for forbidden in ("import hooks", "from hooks", "hooks.run_log"):
            check(
                forbidden not in text,
                f"{name} 出现了 {forbidden!r}：§10 读取方不 import 写者（两边只共享记录格式）",
            )


CASES = [
    ("GET /runs：裸数组、摘要字段、新到旧", case_list_bare_array_and_order),
    ("GET /runs?limit=&before=：取最新 N 条 / 更旧的", case_list_limit_and_before),
    ("运行目录不存在＝空数组，不是错误", case_list_empty_when_dir_missing),
    ("GET /runs/<id>：裸对象，与 §10 记录逐字一致", case_detail_bare_object),
    ("未知 run_id → 404 + {ok:false,error}", case_unknown_run_id_404),
    ("图不存在 → 404 + {ok:false}", case_unknown_graph_404),
    ("单个文件坏 JSON：跳过继续，不整页 500", case_bad_file_skipped),
    ("缺 run_id / 坏 started_at 的记录不下发；v=2 与截断照发", case_bad_records_not_delivered),
    ("不认识的 v：原样返回不崩", case_unknown_version_returned),
    ("读出口脱敏：详情/列表不含宿主机绝对路径", case_readout_scrubbed),
    ("DELETE /runs：{ok:true} 且之后为空", case_delete_clears_runs),
    ("GET /flow：裸对象＝flow.json 本体", case_flow_endpoint),
    ("删图连带删运行记录，接口回 404", case_graph_delete_removes_runs),
    ("保留：删超 90 天的整份文件、只留最近 5000 份", case_retention_days_and_files),
    ("读取方不 import 写者", case_reader_does_not_import_writer),
]


def main():
    try:
        return run_cases("platform_runs", CASES)
    finally:
        _stop()


if __name__ == "__main__":
    sys.exit(main())
