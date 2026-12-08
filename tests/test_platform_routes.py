"""平台 `/api` 路由清单的结构性契约测试：清单逐条零路径、清单完整性、幂等、精修优先。

playbook：**清单是唯一派发表**（`wfplatform/routes.py: API_ROUTES` + `match()`），
所以这里按清单枚举，而不是按人记得的几个接口写零散断言。

- 逐条零命中：清单里每条路由都构造一个合法请求，响应体不许出现宿主机路径；
- 清单完整性：`server.py` 里的路由处理函数与清单双向对上，`/api` 路径字面量不许绕过清单；
- 幂等：脱敏函数过两遍不变（`<workspace>` 不许降级成 `<path>`、不许套娃）；
- 精修优先：`/runs` 里带上下文的 `<workspace>` 不被统一出口降级，`/flow` 的盘符仍是 `<path>`。

直接运行：python tests/test_platform_routes.py
验收用：WF_TEST_PLATFORM_ROOT=<目录> 可指向一份 staging 平台（默认跑仓库里的 wfplatform）。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _entry in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from _harness import check, free_port, port_open, run_cases, skip, wait_until, write_zip

PLATFORM_ROOT = Path(os.environ.get("WF_TEST_PLATFORM_ROOT") or ROOT)
ABS_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|^\\\\|(?<!:)//|~[\\/])")
HOST_WORDS = ("Users", "AppData", "\\\\")
OLD_PLACEHOLDER = "<路径>"

_SERVER = {}
_PROBE = {}


def _platform_root_on_path():
    root = str(PLATFORM_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def _routes_module():
    _platform_root_on_path()
    try:
        from wfplatform import routes as routes_mod
    except ImportError as exc:
        skip(
            "等 backend 交付可枚举的路由清单 wfplatform/routes.py（API_ROUTES + match）；"
            f"现在导入失败：{exc}"
        )
    if not hasattr(routes_mod, "API_ROUTES"):
        skip("等 backend 把路由清单落在 wfplatform/routes.py 的 API_ROUTES（现在没有这个常量）")
    return routes_mod


def _scrub_paths():
    _platform_root_on_path()
    try:
        from wfplatform.redact import scrub_paths
    except ImportError as exc:
        skip(f"等 backend 交付统一脱敏模块 wfplatform/redact.py：现在导入失败（{exc}）")
    return scrub_paths


PLUGIN = '''\
from engine.api import Component

PLUGIN_NAME = "rt1"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "路由清单测试"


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


COMPONENTS = [Echo]
'''


def _platform():
    if "proc" in _SERVER:
        return _SERVER
    tmp = Path(tempfile.mkdtemp(prefix="platform_routes_"))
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
        {"proc": proc, "handle": handle, "port": port, "tmp": tmp, "data": data, "log": log_path}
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
        return status, json.loads(raw), raw
    except ValueError:
        raise AssertionError(f"{method} {path} 的响应不是 JSON：{raw[:400]!r}") from None


def _graph_zip(directory, flow):
    path = write_zip(
        directory,
        "graph.zip",
        {
            "flow.json": json.dumps(flow, ensure_ascii=False),
            "plugins/rt1/__init__.py": "",
            "plugins/rt1/components.py": PLUGIN,
            "plugins/rt1/types.py": 'TYPES = {"num": "数字"}\n',
        },
    )
    return path.read_bytes()


def _flow(name="路由清单图"):
    return {
        "name": name,
        "env": {"DATA_DIR": "D:\\数据\\raw.csv"},
        "nodes": [
            {
                "id": "n1",
                "plugin": "rt1",
                "component": "Echo",
                "config": {},
                "inputs": {},
            }
        ],
    }


def _submit(flow=None):
    state = _platform()
    status, payload, _ = _json(
        "POST",
        "/api/graphs",
        body=_graph_zip(state["tmp"], flow or _flow()),
        content_type="application/zip",
    )
    check(status == 201, f"提交图包应 201，实际 {status}：{payload!r}")
    return payload["uuid"]


def _settle(uuid, timeout=90.0):
    wait_until(
        lambda: _json("GET", f"/api/graphs/{uuid}")[1].get("status")
        not in ("pending", "initializing"),
        timeout,
    )
    return _json("GET", f"/api/graphs/{uuid}")[1]


def _main_graph():
    """一张跑过一轮的图（有 run_id 可挂在 /runs/{run_id} 上）。"""
    if "graph" in _PROBE:
        return _PROBE["graph"]
    uuid = _submit()
    _settle(uuid)
    status, payload, _ = _json("POST", f"/api/graphs/{uuid}/run")
    check(status == 200, f"先跑一轮应 200，实际 {status}：{payload!r}")
    status, listing, _ = _json("GET", f"/api/graphs/{uuid}/runs")
    check(status == 200 and listing, f"跑过一轮后 /runs 应有记录：{status} {listing!r}")
    _PROBE.update({"graph": uuid, "run_id": listing[0]["run_id"]})
    return uuid


def _leaks(text):
    found = [match.group(0) for match in ABS_PATH.finditer(text)]
    return found


def _request_for(route, state):
    """按清单里的一条路由构造合法请求，返回 (method, path, body, content_type)。"""
    method, pattern = route.method, route.pattern
    uuid = _main_graph()
    run_id = _PROBE["run_id"]
    path = pattern.replace("{graph_uuid}", uuid).replace("{run_id}", run_id)
    body, content_type = None, None
    if pattern == "/api/graphs" and method == "POST":
        body = _graph_zip(state["tmp"], _flow("清单新建图"))
        content_type = "application/zip"
    if pattern == "/api/graphs/{graph_uuid}" and method == "DELETE":
        # 删图有破坏性：用一次性的图
        path = f"/api/graphs/{_submit(_flow('清单待删图'))}"
    if pattern.endswith("/runs") and method == "DELETE":
        # 清空记录也是破坏性的：别把主图的 run_id 清掉，换成一次性图
        path = f"/api/graphs/{_submit(_flow('清单清空记录图'))}/runs"
    return method, path, body, content_type


# ---------------------------------------------------------------------------
# 1. 清单逐条：零宿主机路径 + 请求真的被路由接住
# ---------------------------------------------------------------------------

def case_manifest_routes_have_no_host_paths():
    """清单里每条 /api 路由：合法请求能接住（非 404），响应体零宿主机路径。"""
    routes = _routes_module()
    state = _platform()
    entries = list(routes.API_ROUTES)
    check(entries, "API_ROUTES 不该是空的")
    checked = []
    for route in entries:
        method, path, body, content_type = _request_for(route, state)
        status, raw = _request(method, path, body, content_type)
        check(
            status != 404,
            f"{method} {path} 被 404 掉了：清单登记了但路由没接住（{raw[:200]!r}）",
        )
        leaks = _leaks(raw)
        check(
            not leaks,
            f"{method} {path} 的响应里有宿主机路径 {leaks[:3]!r}：所有 /api 响应都要过统一脱敏出口",
        )
        for word in HOST_WORDS:
            check(
                word not in raw,
                f"{method} {path} 的响应里出现了 {word!r}（宿主机路径特征）：{raw[:300]!r}",
            )
        check(
            OLD_PLACEHOLDER not in raw,
            f"{method} {path} 的响应里出现了旧占位符 {OLD_PLACEHOLDER!r}",
        )
        checked.append(f"{method} {path}")
    check(
        len(checked) == len(entries),
        f"清单 {len(entries)} 条，实际打了 {len(checked)} 条：{checked}",
    )


# ---------------------------------------------------------------------------
# 2. 清单完整性（双向）
# ---------------------------------------------------------------------------

_ROUTE_HANDLER = re.compile(
    r"^    def _((?:list|create|get|delete|run|init|clear)_[a-z_]+)\(self",
    re.MULTILINE,
)


def case_manifest_matches_server_handlers():
    """双向对齐：清单每条都有处理函数；server 里每个路由处理函数都登记了（删清单会红）。"""
    routes = _routes_module()
    server_path = PLATFORM_ROOT / "wfplatform" / "server.py"
    source = server_path.read_text(encoding="utf-8")
    actions = {route.action for route in routes.API_ROUTES}

    for action in sorted(actions):
        check(
            re.search(rf"^    def _{action}\(self", source, re.MULTILINE) is not None,
            f"清单登记了 action={action!r}，但 server.py 里没有 def _{action}(self, …)",
        )
    handlers = set(_ROUTE_HANDLER.findall(source))
    unreferenced = sorted(handlers - actions)
    check(
        not unreferenced,
        f"server.py 里这些路由处理函数没登记进 API_ROUTES：{unreferenced}"
        f"（新增接口漏登记 / 清单被删都会走到这里）",
    )
    _platform_root_on_path()
    from wfplatform import routes as routes_mod

    for pattern in routes_mod.api_paths():
        matched = routes_mod.match("GET", pattern.replace("{graph_uuid}", "x").replace("{run_id}", "y"))
        check(
            matched.action is not None or matched.allowed,
            f"清单里的路径 {pattern!r} 用 match() 匹配不上自己（模板或编译表有问题）",
        )


def case_no_api_literal_outside_manifest():
    """`server.py` 里不许有绕过清单的 `/api` 路径字面量（新路由必须进清单）。"""
    routes = _routes_module()
    source = (PLATFORM_ROOT / "wfplatform" / "server.py").read_text(encoding="utf-8")
    literals = set(re.findall(r'"(/api[^"]*)"', source))
    patterns = {route.pattern for route in routes.API_ROUTES}
    unexpected = []
    for literal in sorted(literals):
        if literal in ("/api", "/api/"):
            continue
        covered = any(
            pattern == literal
            or pattern.startswith(literal.rstrip("/") + "/")
            or literal.startswith(pattern.split("{")[0].rstrip("/") + "/")
            for pattern in patterns
        )
        if not covered:
            unexpected.append(literal)
    check(
        not unexpected,
        f"server.py 里有清单之外的 /api 路径字面量：{unexpected}"
        f"（新增接口必须写进 wfplatform/routes.py 的 API_ROUTES）",
    )


def case_every_json_response_goes_through_scrub():
    """结构不变量：JSON 响应只走 `_json`，而 `_json` 必须过统一脱敏出口。

    为什么不能只靠 payload 扫描发现"某条路由绕过了统一出口"：多数路由的载荷本身
    不含路径（uuid / 数字 / 已精修过的记录），绕过也查不出差异。真正的不变量是
    「所有 JSON 体都从 `_json` 写出，`_json` 里过 `self._scrub`」。
    """
    source = (PLATFORM_ROOT / "wfplatform" / "server.py").read_text(encoding="utf-8")
    start = source.index("    def _json(self, status, payload):")
    end = source.index("    def _scrub(self, payload):")
    json_body = source[start:end]
    check(
        "self._scrub(" in json_body,
        "`_json` 没有过统一脱敏出口（self._scrub）：所有 /api 响应都要经过它",
    )
    check(
        "json.dumps(" in json_body,
        "`_json` 应自己序列化响应体（否则脱敏与序列化的顺序会漂）",
    )
    # JSON 体只允许从 _json 写出：别的地方写 wfile 就是绕过出口
    writes = [
        line.strip()
        for line in source.splitlines()
        if "self.wfile.write(" in line
    ]
    offenders = [line for line in writes if "web" in line.lower()]
    check(not offenders, f"这些地方直接写响应体，绕过了 _json：{offenders}")


# ---------------------------------------------------------------------------
# 3. 幂等
# ---------------------------------------------------------------------------

_IDEMPOTENT_SAMPLES = (
    "",
    "daily",
    "C:\\Users\\zhang\\data.csv",
    "C:\\Users\\zh",
    "C:\\Users\\zh\\proj",
    "D:\\Users\\zh\\x",
    "数据在 D:\\数据\\raw.csv 里",
    "<path>",
    "<home>/proj",
    "<workspace>/nope.csv",
    "<graph>/flow.json",
    "见 <path> 与 <home>/proj 两处",
    "\\\\server\\share\\x.csv",
    "http://127.0.0.1:8680/api/graphs",
)


def case_scrub_is_idempotent():
    """同一个字符串喂两遍脱敏结果不变：占位符不降级、不套娃。"""
    scrub_paths = _scrub_paths()
    state = _platform()
    graph_dir = state["data"] / "graphs" / "00000000-0000-0000-0000-000000000000"
    workspace_dir = state["data"] / "workspaces" / "00000000-0000-0000-0000-000000000000"
    for sample in _IDEMPOTENT_SAMPLES:
        once = scrub_paths(sample, graph_dir, workspace_dir)
        twice = scrub_paths(once, graph_dir, workspace_dir)
        check(
            twice == once,
            f"脱敏不幂等：{sample!r} -> {once!r} -> {twice!r}（占位符被二次替换了）",
        )
        check(
            "<path>" not in once.replace("<path>", "", 1) or once.count("<path>") <= sample.count("<path>"),
            f"出现了 <path> 套娃：{sample!r} -> {once!r}",
        )
    # 已经是占位符的文本原样保留（<workspace> 不许降级）
    for placeholder in ("<workspace>", "<graph>", "<home>", "<studio>"):
        check(
            scrub_paths(placeholder, graph_dir, workspace_dir) == placeholder,
            f"占位符 {placeholder} 过一遍脱敏被改了",
        )


def case_real_response_scrub_idempotent():
    """真实响应体再过一遍脱敏：结果不变（统一出口兜底不会破坏精修结果）。"""
    scrub_paths = _scrub_paths()
    uuid = _main_graph()
    state = _platform()
    graph_dir = state["data"] / "graphs" / uuid
    workspace_dir = state["data"] / "workspaces" / uuid
    paths = (
        f"/api/graphs/{uuid}",
        f"/api/graphs/{uuid}/runs",
        f"/api/graphs/{uuid}/runs/{_PROBE['run_id']}",
        f"/api/graphs/{uuid}/flow",
    )
    for path in paths:
        status, raw = _request("GET", path)
        check(status == 200, f"{path} 应 200，实际 {status}：{raw[:200]!r}")
        once = scrub_paths(raw, graph_dir, workspace_dir)
        twice = scrub_paths(once, graph_dir, workspace_dir)
        check(
            twice == once,
            f"{path} 的响应再过一遍脱敏会变（统一出口把精修结果降级了）："
            f"{once[:200]!r} -> {twice[:200]!r}",
        )


# ---------------------------------------------------------------------------
# 4. 精修优先
# ---------------------------------------------------------------------------

def case_precise_placeholders_survive():
    """精修优先：/runs 的 workspace 是 <workspace>、/flow 的盘符仍是 <path>，两条同时成立。"""
    uuid = _main_graph()
    status, record, raw = _json("GET", f"/api/graphs/{uuid}/runs/{_PROBE['run_id']}")
    check(status == 200, f"/runs/<id> 应 200，实际 {status}：{raw[:200]!r}")
    env = (record.get("input") or {}).get("env") or {}
    check(
        "workspace" in env,
        f"记录里应有 input.env.workspace（平台用 -e 注入）：{sorted(env)}",
    )
    check(
        env["workspace"] == "<workspace>",
        f"/runs 里带上下文的占位符应是 <workspace>，不许被统一出口降级成 <path>："
        f"{env['workspace']!r}",
    )
    status, flow, raw = _json("GET", f"/api/graphs/{uuid}/flow")
    check(status == 200, f"/flow 应 200，实际 {status}：{raw[:200]!r}")
    env_data = flow.get("env") or {}
    check(
        env_data.get("DATA_DIR") == "<path>",
        f"/flow 里的盘符路径应是 <path>：{env_data.get('DATA_DIR')!r}",
    )
    check(
        OLD_PLACEHOLDER not in raw,
        f"/flow 响应里出现了旧占位符 {OLD_PLACEHOLDER!r}",
    )


CASES = [
    ("清单逐条：非 404 且响应零宿主机路径", case_manifest_routes_have_no_host_paths),
    ("清单完整性：处理函数与清单双向对上", case_manifest_matches_server_handlers),
    ("清单完整性：server 里没有绕过清单的 /api 字面量", case_no_api_literal_outside_manifest),
    ("结构不变量：所有 JSON 体都过统一脱敏出口", case_every_json_response_goes_through_scrub),
    ("脱敏幂等：字符串过两遍不变、占位符不降级", case_scrub_is_idempotent),
    ("脱敏幂等：真实响应再过一遍不变", case_real_response_scrub_idempotent),
    ("精修优先：<workspace> 与 <path> 同时成立", case_precise_placeholders_survive),
]


def main():
    try:
        return run_cases("platform_routes", CASES)
    finally:
        _stop()


if __name__ == "__main__":
    sys.exit(main())
