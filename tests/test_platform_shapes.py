"""运行平台后端侧「形状」契约测试：`/runs` 坏行跳过、`/flow` 的四种形状、图名原样回。

只按契约写（flow-master 的增补口径），不按实现写。已经实现的形状现在就断言，
**不用 skip 闸门遮住**：只有「整个能力还没开工」才 skip。

直接运行：python tests/test_platform_shapes.py

验收用：WF_TEST_PLATFORM_ROOT=<目录> 可指向一份 staging 平台（默认跑仓库里的 wfplatform）。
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

from _harness import check, free_port, port_open, run_cases, wait_until, write_zip

PLATFORM_ROOT = Path(os.environ.get("WF_TEST_PLATFORM_ROOT") or ROOT)
RUNS_SUBDIR = "runs"
LIST_KEYS = {"run_id", "status", "started_at", "duration_ms", "label"}
ABS_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|^\\\\|(?<!:)//|~[\\/])")
OLD_PLACEHOLDER = "<路径>"

_SERVER = {}
_PROBE = {}

_PLUGIN_SOURCE = '''\
import os

from engine.api import Component

PLUGIN_NAME = "sh1"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "形状测试"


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


class BlowUp(Component):
    """失败原因里带一个工作区里的路径：用来验错误文案脱敏后仍带上下文。"""

    name = "BlowUp"
    title = "带路径的失败"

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
        workspace = os.environ.get("workspace") or "."
        raise RuntimeError(f"读不到文件：{os.path.join(workspace, 'nope.csv')}")


COMPONENTS = [Echo, BlowUp]
'''


# ---------------------------------------------------------------------------
# 平台实例
# ---------------------------------------------------------------------------

def _platform():
    if "proc" in _SERVER:
        return _SERVER
    tmp = Path(tempfile.mkdtemp(prefix="platform_shapes_"))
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
    _SERVER.update(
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
        raise AssertionError(f"平台没在 30 秒内监听 {port}；输出：{text!r}")
    return _SERVER


def _stop():
    proc = _SERVER.get("proc")
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    handle = _SERVER.get("handle")
    if handle is not None:
        handle.close()
    tmp = _SERVER.get("tmp")
    if tmp is not None:
        shutil.rmtree(tmp, ignore_errors=True)
    _SERVER.clear()
    _PROBE.clear()


def _request(method, path, body=None, content_type=None, timeout=120.0):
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
        return response.status, response.read().decode("utf-8", errors="replace")
    finally:
        connection.close()


def _json(method, path, body=None, content_type=None, timeout=120.0):
    status, raw = _request(method, path, body, content_type, timeout)
    try:
        return status, json.loads(raw)
    except ValueError:
        raise AssertionError(f"{method} {path} 的响应不是 JSON：{raw[:400]!r}") from None


def _graph_zip(directory, flow):
    path = write_zip(
        directory,
        "graph.zip",
        {
            "flow.json": json.dumps(flow, ensure_ascii=False),
            "plugins/sh1/__init__.py": "",
            "plugins/sh1/components.py": _PLUGIN_SOURCE,
            "plugins/sh1/types.py": 'TYPES = {"num": "数字"}\n',
        },
    )
    return path.read_bytes()


def _flow(name="形状用例图", component="Echo", config=None, inputs=None):
    return {
        "name": name,
        "nodes": [
            {
                "id": "n1",
                "plugin": "sh1",
                "component": component,
                "config": config or {},
                "inputs": inputs or {},
            }
        ],
    }


def _submit(flow):
    state = _platform()
    status, payload = _json(
        "POST",
        "/api/graphs",
        body=_graph_zip(state["tmp"], flow),
        content_type="application/zip",
    )
    check(status == 201, f"提交图包应 201，实际 {status}：{payload!r}")
    check(isinstance(payload, dict) and payload.get("uuid"), f"应回 uuid：{payload!r}")
    return payload["uuid"]


def _graph_dir(uuid):
    return _platform()["data"] / "graphs" / str(uuid)


def _runs_dir(uuid):
    return _platform()["data"] / RUNS_SUBDIR / str(uuid)


def _record(run_id, started_at, **extra):
    record = {
        "v": 1,
        "run_id": run_id,
        "status": "ok",
        "started_at": started_at,
        "duration_ms": 9.5,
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


def _put(record, uuid):
    directory = _runs_dir(uuid)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{record['run_id']}.json").write_text(
        json.dumps(record, ensure_ascii=False), encoding="utf-8"
    )
    return directory


def _iso(moment):
    return moment.isoformat(timespec="milliseconds")


def _settle(uuid, timeout=90.0):
    """等图不在 pending/initializing（初始化要起子进程）。"""
    wait_until(
        lambda: _json("GET", f"/api/graphs/{uuid}")[1].get("status")
        not in ("pending", "initializing"),
        timeout,
    )
    return _json("GET", f"/api/graphs/{uuid}")[1]


# ---------------------------------------------------------------------------
# 1. /runs 的坏行跳过
# ---------------------------------------------------------------------------

def case_runs_skips_missing_run_id():
    """记录文件里根本没有 run_id 键：跳过该条、不 500，好记录照回且顺序不乱。

    当前红在 backend 侧（不是断言写错）：a49cd59 的读取器「能 json.loads 就收下」，
    没有校验 run_id，列表里会出现 ``run_id: null`` 的行（前端行 key 会重复）。
    flow-master 已把「缺 run_id / started_at 不可解析 → 整条跳过；find() 同样校验、
    坏文件 404 不是 500」派给 backend，在 flow-scrub 同一支上修；落地前这条保持红。
    """
    uuid = _submit(_flow("坏行-缺 run_id"))
    _runs_dir(uuid)
    shutil.rmtree(_runs_dir(uuid), ignore_errors=True)
    directory = _runs_dir(uuid)
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now().astimezone()
    good = ["20260201-100000-aaaa", "20260201-110000-bbbb"]
    for offset, run_id in enumerate(good):
        (directory / f"{run_id}.json").write_text(
            json.dumps(_record(run_id, _iso(now - timedelta(hours=2 - offset))), ensure_ascii=False),
            encoding="utf-8",
        )
    broken = _record("坏行占位", _iso(now))
    broken.pop("run_id")
    (directory / "20260201-120000-broken.json").write_text(
        json.dumps(broken, ensure_ascii=False), encoding="utf-8"
    )

    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"缺 run_id 的那条应被跳过、列表照常 200，实际 {status}：{payload!r}")
    check(isinstance(payload, list), f"列表仍是裸数组：{payload!r}")
    check(
        [item["run_id"] for item in payload] == [good[1], good[0]],
        f"坏行跳过、好记录新到旧，顺序不许乱：{[item.get('run_id') for item in payload]}",
    )


def case_runs_skips_bad_started_at():
    """started_at 不可解析（"昨天下午"）或不是字符串：跳过该条、不 500，排序按剩下的算。

    当前红在 backend 侧：这两个坏值现在被当成正常记录排进列表（顺序还会错）。
    期望见 flow-master 的增补口径；与上一条同一处修复，等 flow-scrub 那一支。
    """
    uuid = _submit(_flow("坏行-坏 started_at"))
    shutil.rmtree(_runs_dir(uuid), ignore_errors=True)
    directory = _runs_dir(uuid)
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now().astimezone()
    good = ["20260202-100000-cccc", "20260202-110000-dddd"]
    for offset, run_id in enumerate(good):
        (directory / f"{run_id}.json").write_text(
            json.dumps(_record(run_id, _iso(now - timedelta(hours=2 - offset))), ensure_ascii=False),
            encoding="utf-8",
        )
    # 不可解析的字符串
    (directory / "20260202-120000-bad1.json").write_text(
        json.dumps(_record("20260202-120000-bad1", "昨天下午"), ensure_ascii=False),
        encoding="utf-8",
    )
    # 不是字符串（数字）
    (directory / "20260202-130000-bad2.json").write_text(
        json.dumps(_record("20260202-130000-bad2", 123456), ensure_ascii=False),
        encoding="utf-8",
    )

    status, payload = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200, f"started_at 坏的条目应被跳过、列表 200，实际 {status}：{payload!r}")
    check(
        [item["run_id"] for item in payload] == [good[1], good[0]],
        f"两条坏行都要跳过：{[item.get('run_id') for item in payload]}",
    )
    for item in payload:
        check(set(item) == LIST_KEYS, f"摘要键不该变：{sorted(item)}")
    status, one = _json("GET", f"/api/graphs/{uuid}/runs/{good[0]}")
    check(status == 200 and isinstance(one, dict), f"坏行不影响好记录的详情：{status} {one!r}")


# ---------------------------------------------------------------------------
# 2. /flow 的四种形状（平台只读文件，不校验拓扑）
# ---------------------------------------------------------------------------

def case_flow_missing_file_404():
    """图目录里没有 flow.json → 404「图定义不存在」。"""
    uuid = _submit(_flow("缺 flow.json"))
    flow_path = _graph_dir(uuid) / "flow.json"
    check(flow_path.is_file(), "夹具：提交后图目录里应有 flow.json")
    flow_path.unlink()
    status, payload = _json("GET", f"/api/graphs/{uuid}/flow")
    check(status == 404, f"缺 flow.json 应 404，实际 {status}：{payload!r}")
    check(
        isinstance(payload, dict) and payload.get("ok") is False,
        f"失败体应是 {{ok:false,error}}：{payload!r}",
    )
    check("图定义不存在" in str(payload.get("error")), f"文案应说明图定义不存在：{payload!r}")


def case_flow_empty_object():
    """flow.json 是空对象 {} → 200 裸对象 {}（不编造字段、不 500）。"""
    uuid = _submit(_flow("空 flow"))
    (_graph_dir(uuid) / "flow.json").write_text("{}", encoding="utf-8")
    status, payload = _json("GET", f"/api/graphs/{uuid}/flow")
    check(status == 200, f"空对象应 200，实际 {status}：{payload!r}")
    check(payload == {}, f"平台只读文件、不许补默认字段：{payload!r}")


def case_flow_single_node_no_edges():
    """单节点无连线 → 200，节点原样。"""
    uuid = _submit(_flow("单节点"))
    status, payload = _json("GET", f"/api/graphs/{uuid}/flow")
    check(status == 200, f"单节点图应 200，实际 {status}：{payload!r}")
    check(isinstance(payload, dict), f"裸对象：{payload!r}")
    nodes = payload.get("nodes")
    check(isinstance(nodes, list) and len(nodes) == 1, f"节点应原样一个：{nodes!r}")
    node = nodes[0]
    check(node.get("id") == "n1", f"节点 id 原样：{node.get('id')!r}")
    check(node.get("plugin") == "sh1", f"节点 plugin 原样：{node.get('plugin')!r}")
    check(node.get("inputs") == {}, f"无连线时 inputs 应是空对象：{node.get('inputs')!r}")


def case_flow_self_loop_not_validated():
    """自环（节点输入指向自己）→ 200，平台不校验拓扑（校验是引擎的事）。"""
    self_loop = {
        "name": "自环图",
        "nodes": [
            {
                "id": "n1",
                "plugin": "sh1",
                "component": "Echo",
                "config": {},
                "inputs": {"value": {"from": "n1", "port": "value"}},
            }
        ],
    }
    uuid = _submit(self_loop)
    status, payload = _json("GET", f"/api/graphs/{uuid}/flow")
    check(status == 200, f"自环图 /flow 仍应 200（平台只读文件），实际 {status}：{payload!r}")
    check(
        payload.get("nodes") == self_loop["nodes"],
        f"平台不许在 /flow 上加校验或改写连线：{payload.get('nodes')!r}",
    )


# ---------------------------------------------------------------------------
# 3. 图名原样回（不许被读出口脱敏）
# ---------------------------------------------------------------------------

def case_graph_name_untouched():
    """图名是 C:\\x\\报表 这种"看起来像路径"的显示名：列表与详情一字不改。"""
    name = "C:\\x\\报表"
    uuid = _submit(_flow(name))
    status, listing = _json("GET", "/api/graphs")
    check(status == 200, f"列表应 200，实际 {status}：{listing!r}")
    check(isinstance(listing, list), f"列表仍是裸数组：{listing!r}")
    picked = [item for item in listing if item.get("uuid") == uuid]
    check(len(picked) == 1, f"列表里应有这张图：{uuid}")
    check(
        picked[0].get("name") == name,
        f"列表里的 name 必须一字不改（显示名不是路径，不许脱敏）：{picked[0].get('name')!r}",
    )
    status, detail = _json("GET", f"/api/graphs/{uuid}")
    check(status == 200, f"详情应 200，实际 {status}：{detail!r}")
    check(
        detail.get("name") == name,
        f"详情里的 name 也必须一字不改：{detail.get('name')!r}",
    )


# ---------------------------------------------------------------------------
# 4. 占位符统一：旧词 <路径> 不许复活；错误文案里的路径要带上下文
# ---------------------------------------------------------------------------

def _raw(*args, **kwargs):
    status, text = _request(*args, **kwargs)
    return status, text


def case_old_placeholder_never_appears():
    """读出口不许再出现旧的中文占位符 <路径>（统一后的词是 <graph>/<workspace>/…/<path>）。"""
    _platform()
    leaked = []
    for path in (
        "/api/graphs",
        f"/api/graphs/{_submit(_flow('旧词扫描图'))}",
    ):
        status, text = _raw("GET", path)
        check(status == 200, f"{path} 应 200，实际 {status}：{text[:200]!r}")
        if OLD_PLACEHOLDER in text:
            leaked.append(path)
    check(
        not leaked,
        f"这些响应里出现了旧占位符 {OLD_PLACEHOLDER!r}：{leaked}",
    )


def case_error_text_keeps_prefix_context():
    """错误文案里的路径要带上下文（<workspace>/nope.csv），不是裸相对路径也不许出现盘符。

    当前红在「占位符统一」那一步（未落地）：老 scrub 会把已知前缀剥掉，只剩 ``nope.csv``。
    统一后应为 ``<workspace>/nope.csv``（不再剥前缀、也不许出现盘符原文）；
    这是等 flow-scrub，不是断言写错，落地前保持红。
    """
    uuid = _submit(_flow("错误文案脱敏图", component="BlowUp"))
    meta = _settle(uuid)
    check(
        meta.get("status") in ("ready", "error"),
        f"图应已初始化（BlowUp 只有 invoke 抛，构造不抛）：{meta.get('status')!r}",
    )
    status, payload = _json("POST", f"/api/graphs/{uuid}/run")
    check(status == 200, f"运行期失败仍应是 200 结构化结果，实际 {status}：{payload!r}")
    text = json.dumps(payload, ensure_ascii=False)
    check(
        not ABS_PATH.search(text),
        f"运行结果里不许出现宿主机绝对路径：{ABS_PATH.search(text).group(0) if ABS_PATH.search(text) else ''}",
    )
    check(
        "<workspace>/nope.csv" in text,
        f"错误文案里的路径应带上下文（<workspace>/nope.csv），实际：{text[:400]!r}",
    )


def _scrub():
    """拿到读出口的脱敏函数（与平台同源的那一份）。"""
    root = str(PLATFORM_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from wfplatform.worker import scrub as scrub_fn

    return scrub_fn


def case_scrub_boundary_match():
    r"""脱敏要按目录边界匹配：前缀相同的兄弟目录不许产出半截壳（<home>ang\data.csv）。

    当前红在「占位符统一 + 边界匹配」未落地（现版 scrub 给 `<路径>` 且是裸字符串替换）。
    """
    scrub = _scrub()
    state = _platform()
    base_dir = state["data"] / "graphs" / "00000000-0000-0000-0000-000000000000"
    workspace_dir = state["data"] / "workspace-probe"
    home = str(Path.home())  # 本机是 C:\Users\zh

    sibling = home + "ang\\data.csv"          # C:\Users\zhang\data.csv：前缀相同、不是主目录
    bare_root = home                            # C:\Users\zh（无尾分隔符）
    child = home + "\\proj"                    # C:\Users\zh\proj
    other_drive = "D:\\Users\\zh\\x"       # 盘符不同，不算主目录

    got = scrub(sibling, base_dir, workspace_dir)
    check(
        got == "<path>",
        f"前缀相同的兄弟目录必须整段换成 <path>，不许留半截壳：{sibling!r} -> {got!r}"
        f"（漏一半比不脱敏更危险：看着像脱敏过、其实泄漏了剩下的 ang\\data.csv）",
    )
    check("ang" not in got, f"半截壳泄漏了剩余路径：{got!r}")

    got = scrub(bare_root, base_dir, workspace_dir)
    check(
        got == "<home>",
        f"主目录本身应换成 <home>：{bare_root!r} -> {got!r}",
    )

    got = scrub(child, base_dir, workspace_dir)
    check(
        got == "<home>/proj",
        f"主目录下的路径应换成 <home>/proj：{child!r} -> {got!r}",
    )

    got = scrub(other_drive, base_dir, workspace_dir)
    check(
        got == "<path>",
        f"别的盘符下的同名路径不算主目录，应换 <path>：{other_drive!r} -> {got!r}",
    )
    check("Users" not in got, f"盘符路径不许留原名片段：{got!r}")


CASES = [
    ("/runs：缺 run_id 的记录被跳过，不 500", case_runs_skips_missing_run_id),
    ("/runs：started_at 不可解析/非字符串被跳过", case_runs_skips_bad_started_at),
    ("/flow：没有 flow.json → 404 图定义不存在", case_flow_missing_file_404),
    ("/flow：空对象 {} 原样回，不补默认字段", case_flow_empty_object),
    ("/flow：单节点无连线原样回", case_flow_single_node_no_edges),
    ("/flow：自环不校验（平台只读文件）", case_flow_self_loop_not_validated),
    ("图名 C:\\x\\报表 在列表与详情里一字不改", case_graph_name_untouched),
    ("读出口不再出现旧占位符 <路径>", case_old_placeholder_never_appears),
    ("错误文案里的路径带 <workspace> 前缀", case_error_text_keeps_prefix_context),
    ("脱敏按目录边界匹配：C:\\Users\\zhang 不许留半截壳", case_scrub_boundary_match),
]


def main():
    try:
        return run_cases("platform_shapes", CASES)
    finally:
        _stop()


if __name__ == "__main__":
    sys.exit(main())
