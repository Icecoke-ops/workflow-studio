"""Studio 服务自检：同一进程里起 StudioServer（部分链路起真实子进程），用 urllib 打 Studio 服务的全部接口并断言。

    python tests/test_studio_api.py

插件临时打到系统临时目录，跑完清理，不往仓库里丢东西。
"""

import csv
import http.client
import io
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from iceengine import __version__ as ENGINE_VERSION  # noqa: E402
from iceengine.loader import DEFAULT_DIR  # noqa: E402
from iceengine.registry import Registry  # noqa: E402
from studio import publish as publish_module  # noqa: E402
from studio import runner as runner_module  # noqa: E402
from studio import server as server_module  # noqa: E402
from studio.contract import (  # noqa: E402
    ApiService,
    ContractError,
    check_debug_start,
    check_debug_stop,
    check_health,
    check_plugins,
    check_publish,
    check_run,
    check_validate,
)
from studio.debug import DebugManager  # noqa: E402
from studio.project import Project, ProjectError  # noqa: E402
from studio.runner import EngineRunner  # noqa: E402
from studio.server import EngineService, StudioServer  # noqa: E402
from websockets.sync.client import connect as ws_connect  # noqa: E402

from _harness import (  # noqa: E402
    DEMO_WORKFLOW,
    children_of,
    expect_raises,
    free_port,
    http_raw,
    plugin_source,
    port_open,
    wait_pid_gone,
    wait_port_closed,
    write_plugin,
    write_zip,
)

DEMO = DEMO_WORKFLOW
DEBUG_DIR = Path(tempfile.gettempdir()) / "workflow-studio"


def debug_path(session, suffix):
    return DEBUG_DIR / f"debug_{session}.{suffix}"


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"[OK] {message}")


def check_run_resources(body, label):
    """run 顶层 resources 必须出现；值可为 null（拿不到用量）或合法对象。"""
    check("resources" in body, f"{label}：run 响应必须有顶层 resources 键")
    resources = body.get("resources")
    if resources is None:
        print(f"[OK] {label}：resources 为 null（拿不到用量的降级路径）")
        return
    check(isinstance(resources, dict), f"{label}：resources 必须是对象：{resources!r}")
    pid = resources.get("pid")
    check(
        isinstance(pid, int) and not isinstance(pid, bool) and pid > 0,
        f"{label}：resources.pid 必须是正整数：{resources!r}",
    )
    cpu_ms = resources.get("cpu_ms")
    check(
        isinstance(cpu_ms, int) and not isinstance(cpu_ms, bool) and cpu_ms >= 0,
        f"{label}：resources.cpu_ms 必须是非负整数（整数毫秒）：{resources!r}",
    )
    peak = resources.get("peak_rss_mb")
    check(
        isinstance(peak, (int, float)) and not isinstance(peak, bool) and peak >= 0,
        f"{label}：resources.peak_rss_mb 必须是非负数：{resources!r}",
    )


def env_reader_source():
    """读环境变量的临时插件组件：把 STUDIO_ENV_TEST 写进工作目录文件。"""
    return plugin_source(
        "envreader",
        class_name="EnvReader",
        extra="import os",
        config_body='return {"path": {"type": "string", "default": "env_seen.txt"}}',
        init_body='self.path = config.get("path", "env_seen.txt")',
        invoke_body=(
            'with open(self.path, "w", encoding="utf-8") as handle:\n'
            '            handle.write(os.environ.get("STUDIO_ENV_TEST", ""))\n'
            "        return {}"
        ),
    )


def make_dir_link(link, target):
    """造一个指向 target 的目录链接（Windows 用 junction）；成功返回 True。"""
    if os.name == "nt":
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return made.returncode == 0
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        return False
    return True


def drop_dir_link(link):
    """摘掉目录链接本身，不碰目标。"""
    if os.name == "nt":
        os.rmdir(link)
    else:
        link.unlink()


def env_reader_workflow(name, path, env=None):
    raw = {
        "name": name,
        "nodes": [
            {
                "id": "r",
                "plugin": "envreader",
                "component": "EnvReader",
                "config": {"path": path},
                "inputs": {},
            }
        ],
    }
    if env is not None:
        raw["env"] = env
    return raw


def wait_health(base, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base + "/api/health", timeout=1) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            time.sleep(0.1)
    return None


class Api:
    """最小 HTTP 客户端：返回 (状态码, Content-Type, 原始文本)。"""

    def __init__(self, base):
        self.base = base

    def call(self, path, payload=None, raw=None):
        data = None
        headers = {}
        if raw is not None:
            data = raw.encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            response = urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as exc:
            response = exc
        body = response.read().decode("utf-8")
        return response.status, response.headers.get("Content-Type", ""), body

    def json(self, path, payload=None, raw=None):
        status, content_type, body = self.call(path, payload, raw)
        return status, content_type, json.loads(body)


class StubPlatform(ThreadingHTTPServer):
    """假平台：只收 POST /api/graphs，记录请求体，按 reply 回包。"""

    daemon_threads = True
    allow_reuse_address = True


class StubPlatformHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.server.calls.append(
            (self.path, self.headers.get("Content-Type"), self.rfile.read(length))
        )
        status, payload = self.server.reply
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_stub_platform(reply):
    """在回环随机端口起一个只回固定包的平台，用来验证 Studio 真的发了 HTTP。"""
    server = StubPlatform(("127.0.0.1", 0), StubPlatformHandler)
    server.reply = reply
    server.calls = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def start_studio(project_dir, *, extra_args=(), cwd=None, env=None):
    """起一个真实项目服务并等到 health 就绪。"""
    port = free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "studio",
            "--serve",
            str(project_dir),
            "--port",
            str(port),
            *extra_args,
        ],
        cwd=str(cwd or ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    health = wait_health(f"http://127.0.0.1:{port}", timeout=15)
    check(
        health is not None,
        f"Studio 项目 {Path(project_dir).name} 启动成功（端口 {port}）",
    )
    return process, Api(f"http://127.0.0.1:{port}"), port


def stop_studio(process):
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def main():
    temp = Path(tempfile.mkdtemp(prefix="studio_api_"))
    workspace = temp / "workspace"
    workspace.mkdir()
    rng = random.Random(42)
    with (workspace / "data.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["x", "y"])
        for _ in range(200):
            x = rng.uniform(0.0, 10.0)
            writer.writerow([x, 2.0 * x + 1.0 + rng.gauss(0.0, 0.5)])
    os.environ["workspace"] = str(workspace)
    server = None
    thread = None
    try:
        registry = Registry().load(DEFAULT_DIR, strict=False)

        env_plugin_root = temp / "env_plugins"
        write_plugin(
            env_plugin_root,
            "envreader",
            {"__init__.py": "", "components.py": env_reader_source()},
        )
        service = EngineService(
            registry,
            project=Project(workspace),
            runner=EngineRunner(
                str(workspace), extra_args=["--plugins-dir", str(env_plugin_root)]
            ),
        )
        check(isinstance(service, ApiService), "服务实例是 ApiService 的子类")

        web = temp / "web"
        web.mkdir()
        server = StudioServer(("127.0.0.1", 0), service, web)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        api = Api(f"http://127.0.0.1:{server.server_address[1]}")

        # 1) 健康检查
        status, content_type, body = api.json("/api/health")
        check(status == 200, "GET /api/health 返回 200")
        check(content_type == "application/json; charset=utf-8", f"Content-Type = {content_type}")
        check(
            body["ok"] is True
            and body["engine"] == ENGINE_VERSION
            and body["plugins"] == 8
            and body["components"] == 39,
            f"健康检查 {body}（engine {ENGINE_VERSION}）",
        )
        check(check_health(body) == body, "health 响应通过 check_health")

        # 2) 插件列表：std 是内置类型插件，其余插件只出组件
        status, _, body = api.json("/api/plugins")
        plugins = {item["name"]: item for item in body["plugins"]}
        check(
            status == 200
            and set(plugins)
            == {"std", "dataio", "dataset", "eval", "feature", "ml", "search", "table"},
            f"插件 {sorted(plugins)}",
        )
        check(check_plugins(body) == body, "plugins 响应通过 check_plugins")
        total = sum(len(item["components"]) for item in plugins.values())
        check(total == 39, f"组件数 {total}")

        std = plugins["std"]
        check(
            std["version"] == "1.0"
            and std["title"] == "标准类型"
            and std["components"] == [],
            f"std 是内置伪插件：v{std['version']} / {std['title']} / components={std['components']}",
        )
        check(len(std["types"]) == 6, f"std 带出 6 个标准类型：{[t['id'] for t in std['types']]}")
        std_types = {t["id"]: t["desc"] for t in std["types"]}
        check(
            "std_1.0@table" in std_types
            and "std_1.0@model" in std_types
            and bool(std_types["std_1.0@table"])
            and bool(std_types["std_1.0@model"]),
            f"std 类型含 table / model 且描述非空：{std_types}",
        )
        check(
            registry.plugins["std"].source == "<builtin>",
            f"std 来源 {registry.plugins['std'].source}",
        )
        linear = next(c for c in plugins["ml"]["components"] if c["name"] == "LinearRegression")
        check(
            linear["input_schema"] == {},
            f"ml.LinearRegression 不再接收 x/y：{linear['input_schema']}",
        )
        train = next(c for c in plugins["ml"]["components"] if c["name"] == "TrainModel")
        x_port = train["input_schema"]["x"]
        check(
            x_port["types"] == ["std_1.0@array"]
            and x_port["type_labels"] == ["std@array"]
            and x_port["required"] is True
            and x_port["title"] == "特征矩阵",
            f"ml.TrainModel.input_schema.x = {x_port}",
        )
        y_port = train["input_schema"]["y"]
        check(
            y_port["types"] == ["std_1.0@array"]
            and y_port["type_labels"] == ["std@array"]
            and y_port["required"] is True
            and y_port["title"] == "目标向量",
            f"ml.TrainModel.input_schema.y = {y_port}",
        )
        model_port = linear["output_schema"]["model"]
        check(
            model_port["type"] == "std_1.0@model"
            and model_port["type_label"] == "std@model",
            f"ml.LinearRegression.output_schema.model = {model_port}",
        )
        select = next(c for c in plugins["table"]["components"] if c["name"] == "SelectColumns")
        check(
            select["config_schema"]["columns"]["type"] == "array",
            f"table.SelectColumns.columns 是数组：{select['config_schema']['columns']}",
        )
        split_xy = next(
            c for c in plugins["dataset"]["components"] if c["name"] == "SplitXY"
        )
        check(
            split_xy["input_schema"]["data"]["types"] == ["std_1.0@table"]
            and split_xy["output_schema"]["x"]["type"] == "std_1.0@array"
            and split_xy["output_schema"]["y"]["type"] == "std_1.0@array",
            "dataset.SplitXY 输入 data@table、输出 x/y 都是 std@array",
        )
        load_csv = next(
            c for c in plugins["dataio"]["components"] if c["name"] == "LoadCSV"
        )
        check(
            load_csv["input_schema"] == {}
            and load_csv["output_schema"]["table"]["type"] == "std_1.0@table",
            "dataio.LoadCSV 无输入、输出 table（std@table）",
        )
        predict = next(c for c in plugins["ml"]["components"] if c["name"] == "PredictModel")
        check(
            predict["input_schema"]["model"]["types"] == ["std_1.0@model"]
            and predict["input_schema"]["x"]["types"] == ["std_1.0@array"]
            and predict["output_schema"]["predictions"]["type"] == "std_1.0@array",
            "ml.PredictModel 端口全部指向 std 类型",
        )
        check(
            predict["output_schema"]["predictions"]["type_label"] == "std@array",
            "ml.PredictModel.predictions 的 type_label = std@array",
        )
        original = registry.components[("ml", "LinearRegression")]
        check(linear["config_schema"] == original.config_schema, "config_schema 原样返回")

        raw = json.loads(DEMO.read_text(encoding="utf-8"))

        # 3) 校验通过
        status, _, body = api.json("/api/validate", {"workflow": raw})
        check(
            status == 200 and body["ok"] is True and body["errors"] == [],
            f"validate 通过，order={body['order']}",
        )
        check(
            body["order"] == ["n1", "n4", "n2", "n3", "n8", "n5", "n6", "n7"],
            "拓扑顺序 n1 -> n4 -> n2 -> n3 -> n8 -> n5 -> n6 -> n7",
        )
        check(check_validate(body) == body, "validate 通过响应通过 check_validate")

        # 4) 校验拒绝
        bad = json.loads(json.dumps(raw))
        bad["nodes"][4]["inputs"]["model"] = {"from": "n1", "port": "table"}
        status, _, body = api.json("/api/validate", {"workflow": bad})
        joined = " | ".join(body["errors"])
        check(
            status == 200 and body["ok"] is False and "类型不匹配" in joined,
            f"validate 拒绝类型错接：{joined}",
        )
        check(body["order"] == [], "校验失败时 order 为空")
        check(check_validate(body) == body, "validate 拒绝响应通过 check_validate")

        # 5) 运行通过
        status, _, body = api.json("/api/run", {"workflow": raw})
        check(status == 200 and body["ok"] is True and body["errors"] == [], "run 执行成功")
        check(check_run(body) == body, "run 成功响应通过 check_run")
        check_run_resources(body, "run 成功")
        nodes = body["nodes"]
        check(
            [n["id"] for n in nodes] == ["n1", "n4", "n2", "n3", "n8", "n5", "n6", "n7"],
            f"节点顺序 {[n['id'] for n in nodes]}",
        )
        check({n["id"] for n in nodes} == set(body["order"]), "ok=true 时 nodes 覆盖全部 order")
        check(all(n["error"] is None for n in nodes), "所有节点 error 均为 null")
        check(
            all(isinstance(n["ms"], (int, float)) and n["ms"] >= 0 for n in nodes),
            "每个节点都带毫秒耗时",
        )
        check(nodes[1]["outputs"]["model"], "n4 输出 model 预览非空")
        check(nodes[4]["outputs"]["model"], "n8 输出已训练 model 预览非空")
        check(nodes[5]["outputs"]["predictions"], "n5 输出 predictions 预览非空")
        metrics = nodes[6]["outputs"]["metrics"]
        match = re.search(r"\br2\s+([0-9.]+)", metrics)
        check(match is not None, "n6 指标表含 r2")
        check(float(match.group(1)) > 0.95, f"r2 = {match.group(1)} > 0.95")
        check((workspace / "regression_out.csv").is_file(), "n7 按 ${workspace} 写出 CSV")

        # 5.5) addition 是编辑器私有区：对象 / 字符串都不影响 validate 与 run
        for addition in (
            {
                "client": "workflow-studio",
                "version": 1,
                "positions": {"n1": {"x": 80, "y": 60}},
                "groups": [],
            },
            "editor-private-block",
        ):
            decorated = json.loads(json.dumps(raw))
            decorated["addition"] = addition
            label = type(addition).__name__
            status, _, body = api.json("/api/validate", {"workflow": decorated})
            check(
                status == 200 and body["ok"] is True,
                f"带 addition（{label}）的 validate 应通过：{body.get('errors')}",
            )
            status, _, body = api.json("/api/run", {"workflow": decorated})
            check(
                status == 200 and body["ok"] is True,
                f"带 addition（{label}）的 run 应通过：{body.get('errors')}",
            )
            check_run_resources(body, f"带 addition（{label}）的 run")

        # 6) 执行期异常：200 + ok:false，已完成的节点照常返回
        broken = json.loads(json.dumps(raw))
        # n2 的特征列改成不存在的列 → 执行期在 SplitXY 报「列不存在」，n1 已完成。
        broken["nodes"][1]["config"]["feature"] = ["nope"]
        status, _, body = api.json("/api/run", {"workflow": broken})
        check(status == 200 and body["ok"] is False, "执行期异常返回 200 + ok:false")
        check(bool(body["errors"]), "执行失败时 errors 非空")
        check(check_run(body) == body, "run 失败响应通过 check_run")
        check_run_resources(body, "run 执行期失败")
        joined = " | ".join(body["errors"])
        check("n2" in joined and "列不存在" in joined, f"错误信息带节点与原因：{joined}")
        by_id = {n["id"]: n for n in body["nodes"]}
        check(
            set(by_id) == {"n1", "n4", "n2"},
            f"已完成节点 + 失败节点仍在：{sorted(by_id)}",
        )
        check(by_id["n1"]["error"] is None and by_id["n1"]["outputs"]["table"], "n1 结果保留")
        check(by_id["n4"]["error"] is None, "n4 模型规格结果保留")
        check(by_id["n2"]["error"] is not None, "n2 标记失败原因")

        # 7) 环境变量只进子进程：A 带 env，B 不带；父进程环境不被污染
        for key in ("STUDIO_ENV_TEST", "workflow", "run_id"):
            os.environ.pop(key, None)
        with_env = env_reader_workflow(
            "env-a", "env_a.txt", {"STUDIO_ENV_TEST": "one"}
        )
        without_env = env_reader_workflow("env-b", "env_b.txt")
        status, _, body = api.json("/api/run", {"workflow": with_env})
        check(
            status == 200 and body["ok"] is True,
            f"带 env 的 run 成功：{body.get('errors')}",
        )
        check_run_resources(body, "带 env 的 run")
        check(
            (workspace / "env_a.txt").read_text(encoding="utf-8") == "one",
            "带 env 的 run 在子进程里读到 STUDIO_ENV_TEST=one",
        )
        status, _, body = api.json("/api/run", {"workflow": without_env})
        check(
            status == 200 and body["ok"] is True,
            f"不带 env 的 run 成功：{body.get('errors')}",
        )
        check_run_resources(body, "不带 env 的 run")
        check(
            (workspace / "env_b.txt").read_text(encoding="utf-8") == "",
            "不带 env 的 run 不继承上一次工作流的 env",
        )
        check(
            all(
                key not in os.environ
                for key in ("STUDIO_ENV_TEST", "workflow", "run_id")
            ),
            "父进程环境不应被 run 污染："
            f"STUDIO_ENV_TEST={os.environ.get('STUDIO_ENV_TEST')!r} "
            f"workflow={os.environ.get('workflow')!r} "
            f"run_id={os.environ.get('run_id')!r}",
        )

        # 8) web 目录为空时 GET / 给提示页
        status, content_type, body = api.call("/")
        check(status == 200 and content_type.startswith("text/html"), f"GET / 返回 HTML（{content_type}）")
        check("python tools/build_web.py" in body, "提示页含构建命令")

        # 9) 真实产物目录：静态文件能取到（含子目录），GET / 回 index.html
        (web / "sub").mkdir()
        (web / "app.js").write_text("console.log('studio');\n", encoding="utf-8")
        (web / "sub" / "x.css").write_text(".studio { color: red; }\n", encoding="utf-8")
        (web / "index.html").write_text("<h1>studio-web-ok</h1>", encoding="utf-8")
        (temp / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")

        status, content_type, body = api.call("/static/app.js")
        check(
            status == 200 and "javascript" in content_type and "charset=utf-8" in content_type,
            f"GET /static/app.js 200（{content_type}）",
        )
        check("studio" in body, "/static/app.js 内容正确")

        status, content_type, body = api.call("/static/sub/x.css")
        check(
            status == 200 and content_type.startswith("text/css") and "charset=utf-8" in content_type,
            f"GET /static/sub/x.css 200（{content_type}）",
        )
        check("color: red" in body, "/static/sub/x.css 子目录内容正确")

        # 越界访问：不能读到 web 目录外面的 secret.txt
        for path in ("/static/../secret.txt", "/static/..%2Fsecret.txt"):
            status, content_type, body = api.call(path)
            payload = json.loads(body)
            check(
                status == 404 and content_type.startswith("application/json"),
                f"GET {path} 404 JSON",
            )
            check(payload["ok"] is False and "未知路径" in payload["errors"][0], f"GET {path} 被拒绝")
            check("TOP-SECRET" not in body, f"GET {path} 没有越出 web 目录")

        status, content_type, body = api.call("/static/")
        check(
            status == 404 and content_type.startswith("application/json"),
            "GET /static/ 空路径 404 JSON",
        )
        check("Traceback" not in body, "GET /static/ 不打堆栈")

        status, content_type, body = api.call("/")
        check(
            status == 200 and content_type.startswith("text/html"),
            f"有 index.html 时 GET / 200（{content_type}）",
        )
        check(
            "studio-web-ok" in body and "python tools/build_web.py" not in body,
            "GET / 返回真实 index.html 而不是占位提示页",
        )

        # 10) 未知路径 404，也是 JSON
        status, content_type, body = api.call("/api/nope")
        check(
            status == 404
            and content_type.startswith("application/json")
            and json.loads(body)["ok"] is False,
            "未知路径 404 JSON",
        )
        status, _, body = api.call("/static/missing.js")
        check(status == 404 and json.loads(body)["ok"] is False, "缺失静态文件 404 JSON")

        # 11) 非法 JSON 请求体
        status, _, body = api.json("/api/validate", raw="not json")
        check(
            status == 400 and body == {"ok": False, "errors": ["请求体不是合法 JSON"]},
            f"非法 JSON 请求体 {body}",
        )

        # 12) 真实启动：python -m studio --serve 走 main()，能起服务、health 正常
        port = free_port()
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "studio",
                "--serve",
                str(workspace),
                "--port",
                str(port),
            ],
            cwd=str(ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            health = wait_health(f"http://127.0.0.1:{port}", timeout=10)
            check(health is not None, f"python -m studio --serve --port {port} 启动成功")
            check(
                health["ok"] is True and health["plugins"] >= 1,
                f"真实进程健康检查 {health}",
            )
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        check(process.returncode is not None, "真实进程已退出")

        released = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", port))
                released = True
                break
            except OSError:
                time.sleep(0.1)
        check(released, f"端口 {port} 已释放")

        # 13) 安全：内部异常不把本机路径/异常原文回给客户端
        original_health = service.health

        def boom():
            raise RuntimeError("boom at C:\\temp\\secret\\file.txt")

        service.health = boom
        try:
            status, _, body = api.json("/api/health")
        finally:
            service.health = original_health
        raw_body = json.dumps(body, ensure_ascii=False)
        check(status == 500, f"内部异常返回 500（{status}）")
        check(
            body == {"ok": False, "errors": ["服务器内部错误"]},
            f"内部异常响应体 {body}",
        )
        check(
            "secret" not in raw_body and "boom" not in raw_body and "temp" not in raw_body,
            "响应体不含本机路径或异常原文",
        )

        # 15) 契约：载荷违反契约时回具体字段消息，不压平成通用错误
        original_health = service.health

        def broken_health():
            return {"ok": True}

        service.health = broken_health
        try:
            status, _, body = api.json("/api/health")
        finally:
            service.health = original_health
        raw_body = json.dumps(body, ensure_ascii=False)
        check(status == 500 and body["ok"] is False, f"契约违规返回 500 + ok:false（{status}）")
        check(
            body["errors"] == ["health.engine 必须是字符串"],
            f"契约违规回具体字段消息：{body['errors']}",
        )
        check(
            "health" in body["errors"][0]
            and "engine" in body["errors"][0]
            and "服务器内部错误" not in raw_body,
            "错误消息含 health.engine 且不是通用内部错误",
        )
        check(
            "ContractError" not in raw_body
            and "Traceback" not in raw_body
            and "contract.py" not in raw_body,
            "响应体不含异常类名或栈信息",
        )

        # 15b) 契约：stat 坏载荷同样回具体字段消息（校验在 EngineService 里）
        original_stat = service._project.stat_file

        def broken_stat(rel):
            return {
                "ok": True,
                "errors": [],
                "path": "a.txt",
                "kind": "file",
                "size": 1,
                "mtime_ns": True,
            }

        service._project.stat_file = broken_stat
        try:
            status, _, body = api.json("/api/stat?path=a.txt")
        finally:
            service._project.stat_file = original_stat
        check(
            status == 500
            and body["errors"] == ["stat.kind=file 时 mtime_ns 必须是整数"],
            f"stat 契约违规回具体字段消息：{status} {body}",
        )

        # 16) 调试会话：start → WebSocket state → stop → 端口与临时文件清理
        def debug_roundtrip(verbose):
            def expect(condition, message):
                if not condition:
                    raise AssertionError(message)
                if verbose:
                    print(f"[OK] {message}")

            status, _, body = api.json("/api/debug/start", {"workflow": raw})
            expect(status == 200 and body.get("ok") is True, f"debug start 成功：{body}")
            expect(check_debug_start(body) == body, "debug start 响应通过 check_debug_start")
            session = body["session"]
            port = body["port"]
            token = body["token"]
            with ws_connect(
                f"ws://127.0.0.1:{port}/?token={token}",
                open_timeout=5,
                close_timeout=2,
            ) as websocket:
                websocket.send(json.dumps({"cmd": "state"}))
                message = json.loads(websocket.recv(timeout=5))
            expect(message.get("type") == "state", f"调试 WebSocket 收到 state：{message.get('type')}")
            status, _, body = api.json("/api/debug/stop", {"session": session})
            expect(status == 200 and body.get("ok") is True, f"debug stop 成功：{body}")
            expect(check_debug_stop(body) == body, "debug stop 响应通过 check_debug_stop")
            expect(wait_port_closed(port), f"stop 后调试端口 {port} 已关闭")
            expect(not debug_path(session, "json").exists(), "调试工作流临时文件已删除")
            expect(not debug_path(session, "port").exists(), "调试端口文件已删除")

        debug_roundtrip(verbose=True)
        # 同一动作连跑 20 次：就绪判定偶发把别人的监听当成自己的钩子，这条能抓住
        started = time.monotonic()
        failures = []
        for _ in range(20):
            try:
                debug_roundtrip(verbose=False)
            except AssertionError as exc:
                failures.append(str(exc))
        check(
            not failures,
            f"start→state→stop 连跑 20 次全过（{time.monotonic() - started:.1f}s，"
            f"失败 {len(failures)} 次，首条：{failures[0] if failures else ''}）",
        )

        # 17) 未知调试会话
        status, _, body = api.json("/api/debug/stop", {"session": "no-such-session"})
        check(
            status == 200 and body.get("ok") is False and bool(body.get("errors")),
            f"未知 session 回 ok:false：{body}",
        )
        check(check_debug_stop(body) == body, "未知 session 响应通过 check_debug_stop")

        # 18) 同一时刻只允许一个调试会话：第二次 start 关掉第一个
        status, _, first = api.json("/api/debug/start", {"workflow": raw})
        status, _, second = api.json("/api/debug/start", {"workflow": raw})
        check(first.get("ok") and second.get("ok"), "连续两次 debug start 都成功")
        check(wait_port_closed(first["port"]), f"第一个调试端口 {first['port']} 已关闭")
        check(port_open(second["port"]), f"第二个调试端口 {second['port']} 可连")
        check(not debug_path(first["session"], "port").exists(), "第一个会话的端口文件已删除")
        check(debug_path(second["session"], "port").exists(), "第二个会话的端口文件已落盘")
        status, _, body = api.json("/api/debug/stop", {"session": second["session"]})
        check(status == 200 and body.get("ok") is True, "第二个调试会话已停止")

        # 19) 超时路径：钩子起了但不监听 → 10 秒超时、无残留
        slow_hook = temp / "slow_hook"
        slow_hook.mkdir()
        (slow_hook / "hook.py").write_text(
            "import time\n\n\n"
            "def install(ctx):\n"
            "    pass\n\n\n"
            "def serve(execution):\n"
            "    time.sleep(60)\n",
            encoding="utf-8",
        )
        slow = DebugManager(hook_dir=slow_hook)
        before = sorted(DEBUG_DIR.glob("debug_*"))
        try:
            started = time.monotonic()
            result = slow.start(raw)
            elapsed = time.monotonic() - started
        finally:
            slow.shutdown()
        check(result.get("ok") is False, f"超时调试 start 回 ok:false：{result.get('errors')}")
        check(check_debug_start(result) == result, "超时响应通过 check_debug_start")
        check(elapsed >= 9.5, f"确实等到 10 秒超时（{elapsed:.1f}s）")
        check(
            any("端口文件" in item for item in result["errors"]),
            f"超时错误含原因：{result['errors']}",
        )
        check(slow.active is False, "超时后没有活动会话")
        check(
            sorted(DEBUG_DIR.glob("debug_*")) == before,
            "超时后无调试临时文件残留",
        )

        # 21) 子进程提前崩：钩子路径不存在 → 快速失败并带 stderr 尾部
        broken = DebugManager(hook_dir=temp / "no_such_hook")
        before = sorted(DEBUG_DIR.glob("debug_*"))
        started = time.monotonic()
        result = broken.start(raw)
        elapsed = time.monotonic() - started
        check(result.get("ok") is False, "崩溃调试 start 回 ok:false")
        check(check_debug_start(result) == result, "崩溃响应通过 check_debug_start")
        check(elapsed < 8, f"提前崩溃没有等满超时（{elapsed:.1f}s）")
        check(
            any("钩子" in item or "不存在" in item for item in result["errors"]),
            f"错误带子进程 stderr：{result['errors']}",
        )
        check(broken.active is False, "崩溃后没有活动会话")
        check(
            sorted(DEBUG_DIR.glob("debug_*")) == before,
            "崩溃后无调试临时文件残留",
        )

        # 22) 真实 Studio 进程把项目 plugins/ 与 -e 透传给调试子进程
        probe_project = temp / "probe_project"
        probe_plugin = probe_project / "plugins" / "probe"
        probe_plugin.mkdir(parents=True)
        (probe_plugin / "__init__.py").write_text("", encoding="utf-8")
        (probe_plugin / "components.py").write_text(
            "import os\n\n"
            "from iceengine.public import Component\n\n"
            "PLUGIN_NAME = 'probe'\n"
            "PLUGIN_VERSION = '0.1'\n"
            "PLUGIN_TITLE = '透传探针'\n\n\n"
            "class Probe(Component):\n"
            "    name = 'Probe'\n"
            "    title = '透传探针'\n"
            "    desc = '验证项目 plugins 与 -e 透传'\n\n"
            "    @staticmethod\n"
            "    def config_schema():\n"
            "        return {}\n\n"
            "    @staticmethod\n"
            "    def input_schema():\n"
            "        return {}\n\n"
            "    @staticmethod\n"
            "    def output_schema():\n"
            "        return {'out': {'type': 'std_1.0@string', 'title': '标记'}}\n\n"
            "    def __init__(self, config):\n"
            "        del config\n"
            "        if os.environ.get('PROBE_FLAG') != 'yes':\n"
            "            raise RuntimeError('PROBE_FLAG 没有透传到调试子进程')\n\n"
            "    def invoke(self):\n"
            "        return {'out': 'ok'}\n\n\n"
            "COMPONENTS = [Probe]\n",
            encoding="utf-8",
        )

        probe_port = free_port()
        probe_studio = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "studio",
                "--serve",
                str(probe_project),
                "--port",
                str(probe_port),
                "-e",
                "PROBE_FLAG=yes",
            ],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            probe_health = wait_health(f"http://127.0.0.1:{probe_port}", timeout=10)
            check(
                probe_health is not None and probe_health["plugins"] == 9,
                f"探针 Studio 健康检查 {probe_health}",
            )
            probe_api = Api(f"http://127.0.0.1:{probe_port}")
            probe_workflow = {
                "name": "probe",
                "nodes": [
                    {
                        "id": "p1",
                        "plugin": "probe",
                        "component": "Probe",
                        "config": {},
                        "inputs": {},
                    }
                ],
            }
            status, _, body = probe_api.json(
                "/api/debug/start", {"workflow": probe_workflow}
            )
            check(
                status == 200 and body.get("ok") is True,
                f"透传后调试子进程启动成功：{body.get('errors')}",
            )
            status, _, body = probe_api.json(
                "/api/debug/stop", {"session": body["session"]}
            )
            check(status == 200 and body.get("ok") is True, "透传调试会话已停止")
        finally:
            probe_studio.terminate()
            try:
                probe_studio.wait(timeout=10)
            except subprocess.TimeoutExpired:
                probe_studio.kill()
                probe_studio.wait()
        check(probe_studio.returncode is not None, "探针 Studio 进程已退出")

        # 23) 父进程被强杀：Windows Job Object 带着调试子进程一起退出
        if os.name == "nt":
            doomed_port = free_port()
            doomed = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "studio",
                    "--serve",
                    str(workspace),
                    "--port",
                    str(doomed_port),
                ],
                cwd=str(ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            session_id = None
            child_port = None
            try:
                check(
                    wait_health(f"http://127.0.0.1:{doomed_port}", timeout=10) is not None,
                    f"强杀用例 Studio 启动成功（端口 {doomed_port}）",
                )
                status, _, body = Api(f"http://127.0.0.1:{doomed_port}").json(
                    "/api/debug/start", {"workflow": raw}
                )
                check(status == 200 and body.get("ok") is True, "强杀用例 debug start 成功")
                session_id = body["session"]
                child_port = body["port"]
                child_pids = children_of(doomed.pid)
                check(len(child_pids) == 1, f"找到调试子进程 PID {child_pids}")
                doomed.terminate()  # 直接杀父进程，不触发任何清理
                doomed.wait(timeout=10)
                check(
                    wait_port_closed(child_port, timeout=5),
                    f"父进程被强杀后调试端口 {child_port} 5 秒内关闭",
                )
                check(
                    wait_pid_gone(child_pids[0], timeout=5),
                    f"调试子进程 {child_pids[0]} 随父进程退出，没有残留",
                )
            finally:
                if doomed.poll() is None:
                    doomed.kill()
                    doomed.wait(timeout=10)
                if session_id:
                    # 强杀父进程来不及清理：两个临时文件都要手工删掉
                    for suffix in ("json", "port"):
                        debug_path(session_id, suffix).unlink(missing_ok=True)

        # 24) 同端口起第二个 Studio：非 0 退出，stderr 说明无法监听
        holder_port = free_port()
        holder = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "studio",
                "--serve",
                str(workspace),
                "--port",
                str(holder_port),
            ],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            check(
                wait_health(f"http://127.0.0.1:{holder_port}", timeout=10) is not None,
                f"占用端口 {holder_port} 的 Studio 已启动",
            )
            err_path = temp / "dup.err"
            with err_path.open("wb") as err_file:
                duplicate = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "studio",
                        "--serve",
                        str(workspace),
                        "--port",
                        str(holder_port),
                    ],
                    cwd=str(ROOT),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=err_file,
                    env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                    timeout=30,
                )
            err_text = err_path.read_text(encoding="utf-8", errors="replace").strip()
            check(
                duplicate.returncode != 0,
                f"同端口第二个 Studio 启动失败（exit {duplicate.returncode}）",
            )
            check("无法监听" in err_text, f"stderr 说明无法监听：{err_text}")
        finally:
            holder.terminate()
            try:
                holder.wait(timeout=10)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait(timeout=10)

        # 25) shutdown 之后的 start 直接拒绝：挡住 server_close 与在飞 start 的竞态
        closed_manager = DebugManager()
        closed_manager.shutdown()
        before = sorted(DEBUG_DIR.glob("debug_*"))
        refused = closed_manager.start(raw)
        after = sorted(DEBUG_DIR.glob("debug_*"))
        check(
            refused == {"ok": False, "errors": ["调试管理器已关闭"]},
            f"shutdown 后 start 被拒绝：{refused}",
        )
        check(check_debug_start(refused) == refused, "拒绝响应通过 check_debug_start")
        check(after == before, "被拒绝的 start 不写临时文件")

        # 26) 项目根由 --serve 决定：从别处启动也按项目根解析 ${workspace} 与 plugins/
        project_root = temp / "startup_project"
        rel_plugin = project_root / "plugins" / "relprobe"
        rel_plugin.mkdir(parents=True)
        elsewhere = temp / "elsewhere"
        elsewhere.mkdir()
        marker = "REL-WORKSPACE-MARKER-7f3a"
        (project_root / "rel_marker.txt").write_text(marker + "\n", encoding="utf-8")
        (rel_plugin / "__init__.py").write_text("", encoding="utf-8")
        (rel_plugin / "components.py").write_text(
            "from iceengine.public import Component, expand_env\n\n"
            "PLUGIN_NAME = 'relprobe'\n"
            "PLUGIN_VERSION = '0.1'\n"
            "PLUGIN_TITLE = '启动目录探针'\n\n\n"
            "class ReadMarker(Component):\n"
            "    name = 'ReadMarker'\n"
            "    title = '读取标记文件'\n"
            "    desc = '用 ${workspace} 读文件，验证调试子进程的 workspace'\n\n"
            "    @staticmethod\n"
            "    def config_schema():\n"
            "        return {'path': {'type': 'string', 'title': '文件', 'required': True}}\n\n"
            "    @staticmethod\n"
            "    def input_schema():\n"
            "        return {}\n\n"
            "    @staticmethod\n"
            "    def output_schema():\n"
            "        return {'content': {'type': 'std_1.0@string', 'title': '内容'}}\n\n"
            "    def __init__(self, config):\n"
            "        self.path = expand_env(config['path'])\n\n"
            "    def invoke(self):\n"
            "        with open(self.path, encoding='utf-8') as handle:\n"
            "            return {'content': handle.read().strip()}\n\n\n"
            "COMPONENTS = [ReadMarker]\n",
            encoding="utf-8",
        )
        rel_workflow = {
            "name": "rel-workspace",
            "nodes": [
                {
                    "id": "p1",
                    "plugin": "relprobe",
                    "component": "ReadMarker",
                    "config": {"path": "${workspace}/rel_marker.txt"},
                    "inputs": {},
                }
            ],
        }
        existing_pythonpath = os.environ.get("PYTHONPATH")
        rel_env = dict(
            os.environ,
            PYTHONPATH=str(ROOT)
            + (os.pathsep + existing_pythonpath if existing_pythonpath else ""),
        )
        rel_env.pop("workspace", None)  # 启动目录由子进程自己的 cwd 决定
        rel_port = free_port()
        rel_studio = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "studio",
                "--serve",
                str(project_root),
                "--port",
                str(rel_port),
            ],
            cwd=str(elsewhere),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=rel_env,
        )
        try:
            rel_health = wait_health(f"http://127.0.0.1:{rel_port}", timeout=10)
            check(
                rel_health is not None and rel_health["plugins"] == 9,
                f"启动目录 Studio 用相对插件目录加载到 9 个插件：{rel_health}",
            )
            rel_api = Api(f"http://127.0.0.1:{rel_port}")
            status, _, body = rel_api.json("/api/run", {"workflow": rel_workflow})
            check(
                status == 200 and body.get("ok") is True,
                f"启动目录 Studio 的 /api/run 成功：{body.get('errors')}",
            )
            check_run_resources(body, "启动目录 Studio run")
            run_content = body["nodes"][0]["outputs"]["content"]
            check(marker in run_content, f"/api/run 读到启动目录的文件：{run_content}")

            status, _, body = rel_api.json("/api/debug/start", {"workflow": rel_workflow})
            check(
                status == 200 and body.get("ok") is True,
                f"启动目录 Studio 的 debug start 成功：{body.get('errors')}",
            )
            rel_session = body["session"]
            try:
                with ws_connect(
                    f"ws://127.0.0.1:{body['port']}/?token={body['token']}",
                    open_timeout=5,
                    close_timeout=2,
                ) as websocket:
                    websocket.send(json.dumps({"cmd": "run_node", "id": "p1"}))
                    deadline = time.monotonic() + 10
                    debug_state = None
                    while debug_state is None and time.monotonic() < deadline:
                        message = json.loads(websocket.recv(timeout=5))
                        if message.get("type") == "error":
                            raise AssertionError(f"调试 run_node 失败：{message.get('message')}")
                        if message.get("type") != "state":
                            continue
                        data = message["data"]
                        if data["nodes"].get("p1", {}).get("status") == "fresh":
                            debug_state = data
                    check(debug_state is not None, "调试子进程 run_node p1 完成")
                debug_content = debug_state["nodes"]["p1"]["outputs"]["content"]
                check(marker in debug_content, f"调试子进程读到启动目录的文件：{debug_content}")
                check(debug_content == run_content, "/api/run 与调试子进程指向同一个文件")
            finally:
                status, _, body = rel_api.json("/api/debug/stop", {"session": rel_session})
                check(status == 200 and body.get("ok") is True, "启动目录调试会话已停止")
        finally:
            rel_studio.terminate()
            try:
                rel_studio.wait(timeout=10)
            except subprocess.TimeoutExpired:
                rel_studio.kill()
                rel_studio.wait()
        check(rel_studio.returncode is not None, "启动目录 Studio 已退出")

        # 27) 项目形状：root / name / launcher / 插件计数 / skipped / errors
        status, _, body = api.json("/api/project")
        check(status == 200, "GET /api/project 返回 200")
        check(
            body["ok"] is True
            and body["root"] == str(workspace.resolve())
            and body["name"] == "workspace"
            and body["launcher"] is None,
            f"project 形状 {body}",
        )
        check(
            body["plugins"] == {"global": 7, "project": 0}
            and body["skipped"] == []
            and body["errors"] == [],
            f"project 插件概况 {body['plugins']} / skipped={body['skipped']}",
        )

        # 28) tree：目录在前、文件带 size、目录不带
        (workspace / "subdir").mkdir(exist_ok=True)
        note_text = "你好，项目\n第二行"
        note_bytes = note_text.encode("utf-8")
        status, _, body = api.json(
            "/api/file", {"path": "note.txt", "text": note_text}
        )
        check(
            status == 200 and body["ok"] is True and body["size"] == len(note_bytes),
            f"写文件 size 按字节 {body}",
        )
        check(
            (workspace / "note.txt").read_bytes() == note_bytes,
            "盘上字节与写入一致",
        )
        status, _, body = api.json("/api/file?path=note.txt")
        check(
            status == 200
            and body["ok"] is True
            and body["kind"] == "text"
            and body["text"] == note_text
            and body["size"] == len(note_bytes),
            f"读文件往返 {body['kind']} / {body['size']}",
        )

        status, _, body = api.json("/api/tree?path=")
        entries = body["entries"]
        kinds = [entry["kind"] for entry in entries]
        check(
            status == 200
            and body["ok"] is True
            and kinds == sorted(kinds, key=lambda kind: kind != "dir"),
            f"tree 目录在前：{[(e['name'], e['kind']) for e in entries]}",
        )
        dir_entry = next(e for e in entries if e["name"] == "subdir")
        file_entry = next(e for e in entries if e["name"] == "note.txt")
        check(dir_entry["kind"] == "dir" and "size" not in dir_entry, "目录条目不带 size")
        check(
            file_entry["kind"] == "file" and file_entry["size"] == len(note_bytes),
            f"文件条目带 size：{file_entry}",
        )
        status, _, body = api.json("/api/tree?path=subdir")
        check(
            status == 200 and body["ok"] is True and body["entries"] == [],
            "空目录 tree 为空",
        )

        # 29) 路径越界一律拒绝，项目外不落文件
        outside = temp / "outside.txt"
        outside.write_text("SECRET-OUTSIDE", encoding="utf-8")
        for rel in (
            "../outside.txt",
            str(outside),
            "C:\\x",
            "\\\\server\\share\\x",
            "..\\outside.txt",
        ):
            status, _, body = api.json(
                "/api/file?path=" + urllib.parse.quote(rel, safe="")
            )
            check(
                status == 200 and body["ok"] is False and bool(body["errors"]),
                f"越界读被拒 {rel!r}：{body.get('errors')}",
            )
        status, _, body = api.json(
            "/api/file", {"path": "../outside_write.txt", "text": "x"}
        )
        check(
            status == 200 and body["ok"] is False,
            f"越界写被拒：{body.get('errors')}",
        )
        check(
            not (temp / "outside_write.txt").exists(),
            "越界写不能在项目外落文件",
        )
        # 链接逃逸：_rel_parts 挡不住，必须靠 resolve 后的根内判定
        link = workspace / "escape_link"
        if os.name == "nt":
            made = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(temp)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            check(made.returncode == 0, "应为越界用例创建 junction")
        else:
            os.symlink(temp, link, target_is_directory=True)
        status, _, body = api.json(
            "/api/file?path=" + urllib.parse.quote("escape_link/outside.txt", safe="")
        )
        check(
            status == 200 and body["ok"] is False,
            f"链接越界读被拒：{body.get('errors')}",
        )
        status, _, body = api.json(
            "/api/file",
            {"path": "escape_link/outside_write.txt", "text": "x"},
        )
        check(
            status == 200 and body["ok"] is False,
            f"链接越界写被拒：{body.get('errors')}",
        )
        check(
            not (temp / "outside_write.txt").exists(),
            "链接越界写不能在项目外落文件",
        )
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()
        status, _, body = api.json("/api/file?path=missing.txt")
        check(
            status == 200 and body["ok"] is False and bool(body["errors"]),
            f"缺失文件 ok:false：{body}",
        )

        # 30) 二进制与 >1 MiB
        (workspace / "bin.dat").write_bytes(b"\x00\x01\x02\xff")
        status, _, body = api.json("/api/file?path=bin.dat")
        check(
            status == 200 and body["kind"] == "binary" and body["text"] is None,
            f"二进制判 binary：{body}",
        )
        big = "a" * (1024 * 1024 + 1)
        (workspace / "big.txt").write_text(big, encoding="utf-8")
        status, _, body = api.json("/api/file?path=big.txt")
        check(
            status == 200
            and body["kind"] == "too_large"
            and body["text"] is None
            and body["size"] == len(big),
            f">1MiB 判 too_large：{body['kind']} / {body['size']}",
        )

        # 31) mkdir / rename / delete 成功与失败路径
        status, _, body = api.json("/api/mkdir", {"path": "newdir"})
        check(
            status == 200 and body["ok"] is True and (workspace / "newdir").is_dir(),
            f"mkdir 成功：{body}",
        )
        status, _, body = api.json("/api/mkdir", {"path": "newdir"})
        check(
            status == 200 and body["ok"] is False,
            f"mkdir 已存在 ok:false：{body.get('errors')}",
        )

        (workspace / "newdir" / "a.txt").write_text("a", encoding="utf-8")
        status, _, body = api.json(
            "/api/rename", {"path": "newdir/a.txt", "new_name": "b.txt"}
        )
        check(
            status == 200
            and body["ok"] is True
            and body["path"] == "newdir/b.txt"
            and (workspace / "newdir" / "b.txt").is_file()
            and not (workspace / "newdir" / "a.txt").exists(),
            f"rename 成功：{body}",
        )
        (workspace / "newdir" / "c.txt").write_text("c", encoding="utf-8")
        status, _, body = api.json(
            "/api/rename", {"path": "newdir/c.txt", "new_name": "b.txt"}
        )
        check(
            status == 200 and body["ok"] is False,
            f"rename 撞已有名 ok:false：{body.get('errors')}",
        )
        status, _, body = api.json(
            "/api/rename", {"path": "newdir/c.txt", "new_name": "sub/x"}
        )
        check(
            status == 200 and body["ok"] is False,
            f"rename 新名带分隔符被拒：{body.get('errors')}",
        )

        status, _, body = api.json("/api/delete", {"path": "newdir"})
        check(
            status == 200 and body["ok"] is False,
            f"delete 非空目录 ok:false：{body.get('errors')}",
        )
        status, _, body = api.json("/api/delete", {"path": "newdir/b.txt"})
        check(status == 200 and body["ok"] is True, f"delete 文件成功：{body}")
        status, _, body = api.json("/api/delete", {"path": "newdir/c.txt"})
        check(status == 200 and body["ok"] is True, f"delete 遗留文件成功：{body}")
        status, _, body = api.json("/api/delete", {"path": "newdir"})
        check(status == 200 and body["ok"] is True, f"delete 空目录成功：{body}")
        status, _, body = api.json("/api/delete", {"path": "."})
        check(
            status == 200 and body["ok"] is False,
            f"delete 根被拒：{body.get('errors')}",
        )

        # 31b) rename 非法名字矩阵：全部 200 + ok:false，盘上不出现坏名字
        source = workspace / "rename_src.txt"
        source.write_text("x", encoding="utf-8")
        bad_names = [
            "a:b",
            "a<b",
            "a>b",
            'a"b',
            "a|b",
            "a?b",
            "a*b",
            "a\tb",
            "a.",
            "a ",
            "CON",
            "con.txt",
            "COM1",
            "LPT9.txt",
            "..",
        ]
        for bad in bad_names:
            status, _, body = api.json(
                "/api/rename", {"path": "rename_src.txt", "new_name": bad}
            )
            check(
                status == 200 and body["ok"] is False and bool(body["errors"]),
                f"rename 拒绝非法名字 {bad!r}：{body}",
            )
        listing = set(os.listdir(workspace))
        for bad in bad_names:
            check(bad not in listing, f"盘上不应出现坏名字 {bad!r}")
        check(source.is_file(), "非法名失败后源文件仍在")
        status, _, body = api.json(
            "/api/rename", {"path": "rename_src.txt", "new_name": "renamed.txt"}
        )
        check(
            status == 200
            and body["ok"] is True
            and body["path"] == "renamed.txt"
            and (workspace / "renamed.txt").is_file()
            and not source.exists(),
            f"合法 rename 仍成功：{body}",
        )
        api.json("/api/delete", {"path": "renamed.txt"})

        # 31c) 孤立代理项：200 + ok:false + 恰为「文本不是合法 UTF-8」，不落盘
        status, _, body = api.json(
            "/api/file", raw='{"path":"bad.txt","text":"\\ud800"}'
        )
        check(
            status == 200
            and body == {"ok": False, "errors": ["文本不是合法 UTF-8"]},
            f"孤立代理项应被拒：{body}",
        )
        check(not (workspace / "bad.txt").exists(), "非法文本不能落盘")

        # 31d) 静态路径里的 NUL：404 JSON 而不是 500
        status, content_type, text = api.call("/static/%00")
        check(
            status == 404 and content_type.startswith("application/json"),
            f"GET /static/%00 应 404 JSON（{status} / {content_type}）",
        )
        check(json.loads(text)["ok"] is False, "GET /static/%00 回 ok:false")
        check("Traceback" not in text, "GET /static/%00 不打堆栈")

        # 31e) Host / Origin 守卫
        port = server.server_address[1]
        status, raw_body = http_raw(port, "GET", "/api/health", {"Host": "evil.example"})
        check(
            status == 403 and json.loads(raw_body)["ok"] is False,
            f"Host: evil.example 应 403（{status}）",
        )
        for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
            status, raw_body = http_raw(port, "GET", "/api/health", {"Host": host})
            check(
                status == 200 and json.loads(raw_body)["ok"] is True,
                f"Host: {host} 应 200（{status}）",
            )
        status, raw_body = http_raw(
            port, "GET", "/api/health", {"Host": f"localhost:{port + 1}"}
        )
        check(status == 403, f"Host 端口不符应 403（{status}）")

        status, raw_body = http_raw(
            port,
            "POST",
            "/api/mkdir",
            {"Origin": "http://evil.example"},
            {"path": "origin_evil_dir"},
        )
        check(
            status == 403 and json.loads(raw_body)["ok"] is False,
            f"跨源 Origin 应 403（{status}）",
        )
        check(not (workspace / "origin_evil_dir").exists(), "跨源 Origin 不能建目录")

        status, raw_body = http_raw(
            port,
            "POST",
            "/api/mkdir",
            {"Origin": f"http://127.0.0.1:{port}"},
            {"path": "origin_ok_dir"},
        )
        check(
            status == 200 and json.loads(raw_body)["ok"] is True,
            f"同源 Origin 应 200（{status}）",
        )
        check((workspace / "origin_ok_dir").is_dir(), "同源 Origin 的目录真的建出")

        status, raw_body = http_raw(
            port, "POST", "/api/mkdir", None, {"path": "no_origin_dir"}
        )
        check(
            status == 200 and json.loads(raw_body)["ok"] is True,
            f"无 Origin 应 200（{status}）",
        )
        check((workspace / "no_origin_dir").is_dir(), "无 Origin 的目录真的建出")

        # 31f) 盘符根（仅 Windows，只读）：根内路径可解析，.. 仍拒绝
        if os.name == "nt" and Path("C:\\").is_dir():
            drive = Project("C:\\")
            resolved = drive.resolve("Windows")
            check(
                resolved.is_relative_to(Path("C:\\")),
                f"盘符根内的路径应解析成功：{resolved}",
            )
            expect_raises(ProjectError, lambda: drive.resolve(".."), "路径不能包含 ..")

        # 31g) 新建路径名字规则：mkdir/write 复用 rename 的逐段校验，坏名字不落盘
        status, _, body = api.json("/api/mkdir", {"path": "foo."})
        check(
            status == 200
            and body["ok"] is False
            and any("点或空格结尾" in item for item in body["errors"]),
            f"mkdir 拒绝尾点名字：{body}",
        )
        status, _, body = api.json("/api/file", {"path": "w.", "text": "x"})
        check(
            status == 200
            and body["ok"] is False
            and any("点或空格结尾" in item for item in body["errors"]),
            f"write 拒绝尾点名字：{body}",
        )
        status, _, body = api.json("/api/file", {"path": "x ", "text": "x"})
        check(
            status == 200
            and body["ok"] is False
            and any("点或空格结尾" in item for item in body["errors"]),
            f"write 拒绝尾空格名字：{body}",
        )
        status, _, body = api.json("/api/file", {"path": "CON.txt", "text": "x"})
        check(
            status == 200
            and body["ok"] is False
            and any("保留名" in item for item in body["errors"]),
            f"write 拒绝保留名：{body}",
        )
        status, _, body = api.json("/api/mkdir", {"path": "sub/NUL"})
        check(
            status == 200
            and body["ok"] is False
            and any("保留名" in item for item in body["errors"]),
            f"mkdir 拒绝保留名：{body}",
        )
        names = set(os.listdir(workspace))
        for bad in ("foo", "w", "x", "CON.txt"):
            check(bad not in names, f"坏名字不应落盘：{bad!r}")

        # 正常嵌套路径仍可用：父目录存在时逐段新建，写入字节一致
        status, _, body = api.json("/api/mkdir", {"path": "nested"})
        check(status == 200 and body["ok"] is True, f"mkdir nested：{body}")
        status, _, body = api.json("/api/mkdir", {"path": "nested/dir"})
        check(
            status == 200 and body["ok"] is True and body["path"] == "nested/dir",
            f"mkdir nested/dir：{body}",
        )
        status, _, body = api.json(
            "/api/file", {"path": "nested/dir/a.txt", "text": "hi"}
        )
        check(
            status == 200
            and body["ok"] is True
            and body["size"] == 2
            and (workspace / "nested" / "dir" / "a.txt").read_bytes() == b"hi",
            f"write nested/dir/a.txt：{body}",
        )

        # 31h) /api/stat 与保存响应：size/mtime_ns 与盘上一致、外部改动可见、缺失/目录/越界/缺参
        stat_target = workspace / "nested" / "dir" / "a.txt"
        expected = os.stat(stat_target)
        status, _, body = api.json("/api/stat?path=nested/dir/a.txt")
        check(
            status == 200
            and body["ok"] is True
            and body["kind"] == "file"
            and body["path"] == "nested/dir/a.txt"
            and body["size"] == expected.st_size == 2
            and body["mtime_ns"] == expected.st_mtime_ns,
            f"stat 正常文件与 os.stat 一致：{body}",
        )

        status, _, saved = api.json(
            "/api/file", {"path": "nested/dir/a.txt", "text": "hello"}
        )
        check(
            status == 200
            and saved["ok"] is True
            and saved["size"] == 5
            and isinstance(saved.get("mtime_ns"), int)
            and saved["mtime_ns"] > 0,
            f"保存响应带 mtime_ns：{saved}",
        )
        status, _, body = api.json("/api/stat?path=nested/dir/a.txt")
        check(
            status == 200
            and body["kind"] == "file"
            and body["size"] == saved["size"] == 5
            and body["mtime_ns"] == saved["mtime_ns"],
            f"保存响应的 mtime_ns 与随后 stat 一致：{body}",
        )

        before = body["mtime_ns"]
        bumped = before + 1_000_000_000
        stat_target.write_text("external", encoding="utf-8")
        os.utime(stat_target, ns=(expected.st_atime_ns, bumped))
        status, _, body = api.json("/api/stat?path=nested/dir/a.txt")
        check(
            status == 200
            and body["kind"] == "file"
            and body["size"] == 8
            and body["mtime_ns"] == bumped
            and body["mtime_ns"] != before,
            f"外部改文件后 mtime_ns 变化：{before} -> {body['mtime_ns']}",
        )

        status, _, body = api.json("/api/stat?path=nested/dir")
        check(
            status == 200
            and body["ok"] is True
            and body["kind"] == "dir"
            and body["size"] is None
            and body["mtime_ns"] is None,
            f"stat 目录 kind=dir 且无版本：{body}",
        )

        api.json("/api/file", {"path": "stat_gone.txt", "text": "x"})
        api.json("/api/delete", {"path": "stat_gone.txt"})
        status, _, body = api.json("/api/stat?path=stat_gone.txt")
        check(
            status == 200
            and body["ok"] is True
            and body["kind"] == "missing"
            and body["size"] is None
            and body["mtime_ns"] is None,
            f"stat 缺失文件 kind=missing：{body}",
        )

        for bad_rel in ("../x", "/abs.txt", "C:/abs.txt"):
            quoted = urllib.parse.quote(bad_rel, safe="")
            status, _, stat_body = api.json("/api/stat?path=" + quoted)
            status_file, _, file_body = api.json("/api/file?path=" + quoted)
            check(
                status == status_file == 200
                and stat_body["ok"] is False
                and stat_body["errors"] == file_body["errors"],
                f"stat 与 file 同口径拒绝越界 {bad_rel!r}：{stat_body['errors']}",
            )

        # 链接逃逸：与 /api/file 同一口径（resolve 后不在根内）
        stat_link = workspace / "stat_escape_link"
        outside = temp / "stat_outside"
        outside.mkdir(exist_ok=True)
        if os.name == "nt":
            made = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(stat_link), str(outside)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            check(made.returncode == 0, "应为 stat 越界用例创建 junction")
        else:
            os.symlink(outside, stat_link, target_is_directory=True)
        try:
            status, _, stat_body = api.json("/api/stat?path=stat_escape_link")
            status_file, _, file_body = api.json("/api/file?path=stat_escape_link")
            check(
                status == status_file == 200
                and stat_body["ok"] is False
                and stat_body["errors"] == file_body["errors"],
                f"stat 与 file 同口径拒绝链接逃逸：{stat_body['errors']}",
            )
        finally:
            if os.name == "nt":
                os.rmdir(stat_link)
            else:
                stat_link.unlink()

        status, _, body = api.json("/api/stat")
        check(
            status == 400 and body["errors"] == ["缺少 path 查询参数"],
            f"stat 缺 path 返回 400：{status} {body}",
        )

        # 31i) 超限请求体：先读空再回 413 JSON，客户端不会被连接重置
        # 注意：>32 MiB 的实现边界是「读 32 MiB 就关」，那种情况允许重置，这里不测。
        limit = server_module.StudioHandler.max_body
        over = limit + 33  # 16,777,249：刚过上限，客户端会一次 sendall 写完
        text_skeleton = '{"path": "too_big.txt", "text": ""}'
        huge_text = "x" * (over - len(text_skeleton))
        huge_raw = f'{{"path": "too_big.txt", "text": "{huge_text}"}}'
        check(
            len(huge_raw.encode("utf-8")) == over,
            f"构造的请求体应为 {over} 字节：{len(huge_raw.encode('utf-8'))}",
        )
        status, content_type, text = api.call("/api/file", raw=huge_raw)
        check(
            status == 413
            and content_type.startswith("application/json")
            and json.loads(text) == {"ok": False, "errors": [f"请求体超过 {limit} 字节"]},
            f"超限请求体应 413 JSON：{status} {text[:120]}",
        )
        check(not (workspace / "too_big.txt").exists(), "超限请求体不能落文件")

        port = server.server_address[1]
        status, raw_body = http_raw(
            port,
            "POST",
            "/api/file",
            {"Host": "evil.example"},
            {"path": "too_big.txt", "text": huge_text},
        )
        bad_host = json.loads(raw_body.decode("utf-8"))
        check(
            status == 403
            and bad_host["ok"] is False
            and any("Host 不被允许" in item for item in bad_host["errors"]),
            f"坏 Host 带大 body 仍回 403 JSON：{status} {bad_host}",
        )

        status, content_type, text = api.call("/api/nope", raw=huge_raw)
        not_found = json.loads(text)
        check(
            status == 404
            and content_type.startswith("application/json")
            and not_found["errors"] == ["未知路径：/api/nope"],
            f"未知路由带大 body 仍回 404 JSON：{status} {not_found}",
        )

        # 31j) rename / delete 只作用于项目里看到的条目：不跟随 junction / 符号链接
        # 真实目录放在项目内（plugins 常用 junction 指到项目里的目录），rename 不能改名它
        real_dir = workspace / "plugin_real"
        real_dir.mkdir()
        (real_dir / "keep.txt").write_text("KEEP", encoding="utf-8")
        link = workspace / "plugin_link"
        check(make_dir_link(link, real_dir), "应为链接 rename 用例创建目录链接")
        status, _, body = api.json(
            "/api/rename", {"path": "plugin_link", "new_name": "plugin_linked"}
        )
        check(
            status == 200 and body["ok"] is True and body["path"] == "plugin_linked",
            f"rename 链接条目成功：{body}",
        )
        check(
            real_dir.is_dir()
            and (real_dir / "keep.txt").read_text(encoding="utf-8") == "KEEP",
            "rename 链接没有动真实目录的名字与内容",
        )
        check(
            os.path.lexists(workspace / "plugin_linked")
            and not os.path.lexists(workspace / "plugin_link"),
            "链接名换成了新名字",
        )

        # 指向空目录的 junction：只摘链接，真实空目录必须还在
        empty_real = workspace / "plugin_empty"
        empty_real.mkdir()
        empty_link = workspace / "plugin_empty_link"
        check(make_dir_link(empty_link, empty_real), "应为链接 delete 用例创建目录链接")
        status, _, body = api.json("/api/delete", {"path": "plugin_empty_link"})
        check(status == 200 and body["ok"] is True, f"delete 空目录链接成功：{body}")
        check(
            not os.path.lexists(empty_link) and empty_real.is_dir(),
            "delete 链接没有删掉它指向的真实空目录",
        )

        status, _, body = api.json("/api/delete", {"path": "plugin_linked"})
        check(status == 200 and body["ok"] is True, f"delete 链接条目成功：{body}")
        check(not os.path.lexists(workspace / "plugin_linked"), "链接条目已删除")
        check(
            (real_dir / "keep.txt").read_text(encoding="utf-8") == "KEEP",
            "delete 链接没有删掉真实目录与内容",
        )
        shutil.rmtree(real_dir)
        empty_real.rmdir()

        # 父目录是越界链接时，rename / delete 仍然拒绝，且不碰链接目标
        ops_outside = temp / "ops_outside"
        ops_outside.mkdir()
        (ops_outside / "victim.txt").write_text("VICTIM", encoding="utf-8")
        escape_ops = workspace / "ops_escape"
        check(
            make_dir_link(escape_ops, ops_outside),
            "应为越界 rename/delete 用例创建目录链接",
        )
        try:
            status, _, body = api.json(
                "/api/rename",
                {"path": "ops_escape/victim.txt", "new_name": "moved.txt"},
            )
            check(
                status == 200
                and body["ok"] is False
                and any("越出项目根" in item for item in body["errors"]),
                f"越界链接下的 rename 被拒：{body.get('errors')}",
            )
            status, _, body = api.json(
                "/api/delete", {"path": "ops_escape/victim.txt"}
            )
            check(
                status == 200
                and body["ok"] is False
                and any("越出项目根" in item for item in body["errors"]),
                f"越界链接下的 delete 被拒：{body.get('errors')}",
            )
            check(
                (ops_outside / "victim.txt").read_text(encoding="utf-8") == "VICTIM"
                and not (ops_outside / "moved.txt").exists(),
                "越界链接目标里的文件原样保留",
            )
        finally:
            drop_dir_link(escape_ops)

        # 普通目录的 rename / delete 行为不变
        (workspace / "plain_dir").mkdir()
        status, _, body = api.json(
            "/api/rename", {"path": "plain_dir", "new_name": "plain_renamed"}
        )
        check(
            status == 200
            and body["ok"] is True
            and (workspace / "plain_renamed").is_dir()
            and not (workspace / "plain_dir").exists(),
            f"普通目录 rename 成功：{body}",
        )
        status, _, body = api.json("/api/delete", {"path": "plain_renamed"})
        check(
            status == 200
            and body["ok"] is True
            and not (workspace / "plain_renamed").exists(),
            f"普通空目录 delete 成功：{body}",
        )

        # 32) 项目 plugins：非插件目录进 skipped（source=project）；根下文件（含 zip）不参与扫描
        # 契约 §2.1：插件 = 插件根下的子目录；没有 components.py 的子目录进 skipped。
        unrelated_project = temp / "unrelated_project"
        project_plugins = unrelated_project / "plugins"
        (project_plugins / "not_a_plugin").mkdir(parents=True)
        (project_plugins / "not_a_plugin" / "readme.txt").write_text(
            "not a plugin", encoding="utf-8"
        )
        write_zip(
            project_plugins, "stale_plugin.zip", {"stale_plugin/__init__.py": ""}
        )
        unrelated_studio = None
        try:
            unrelated_studio, unrelated_api, _ = start_studio(unrelated_project)
            status, _, body = unrelated_api.json("/api/project")
            check(
                status == 200
                and body["ok"] is True
                and len(body["skipped"]) == 1
                and body["skipped"][0]["file"] == "not_a_plugin"
                and body["skipped"][0]["source"] == "project"
                and isinstance(body["skipped"][0]["reason"], str)
                and body["skipped"][0]["reason"],
                f"项目 plugins 里的非插件目录进 skipped：{body['skipped']}",
            )
            check(
                body["plugins"] == {"global": 7, "project": 0},
                f"根下 zip 不参与扫描，全局插件照常加载：{body['plugins']}",
            )
            status, _, health_body = unrelated_api.json("/api/health")
            check(
                health_body["plugins"] == 8,
                f"跳过非插件目录后仍是 8 个插件（std + 全局 7）：{health_body}",
            )
        finally:
            if unrelated_studio is not None:
                stop_studio(unrelated_studio)

        # 33) 与全局插件同名：project() ok:false、计数 0，文件接口照常
        conflict_project = temp / "conflict_project"
        shutil.copytree(DEFAULT_DIR / "dataio", conflict_project / "plugins" / "dataio")
        conflict_studio = None
        try:
            conflict_studio, conflict_api, _ = start_studio(conflict_project)
            status, _, health_body = conflict_api.json("/api/health")
            check(
                health_body["plugins"] == 0 and health_body["components"] == 0,
                f"冲突时 health 计数为 0：{health_body}",
            )
            status, _, body = conflict_api.json("/api/project")
            joined = " | ".join(body["errors"])
            check(
                status == 200 and body["ok"] is False,
                f"冲突时 project ok:false：{joined}",
            )
            check("插件名重复" in joined, f"错误含插件名重复：{joined}")
            check("dataio" in joined, f"错误含插件名：{joined}")
            check(
                not re.search(r"[A-Za-z]:[\\/]", joined),
                f"冲突文案不能含盘符路径：{joined}",
            )
            check("\\\\" not in joined, f"冲突文案不能含 UNC 前缀：{joined}")
            for path in (
                DEFAULT_DIR / "dataio",
                conflict_project / "plugins" / "dataio",
            ):
                check(
                    str(path.resolve()) not in joined,
                    f"冲突文案不能含宿主机路径 {path}：{joined}",
                )
            status, _, body = conflict_api.json("/api/validate", {"workflow": raw})
            check(status == 200 and body["ok"] is False, "冲突时 validate 回 ok:false")
            status, _, body = conflict_api.json("/api/tree?path=")
            check(status == 200 and body["ok"] is True, "冲突时文件接口照常")
            status, _, body = conflict_api.json(
                "/api/file", {"path": "still_works.txt", "text": "ok"}
            )
            check(
                body["ok"] is True
                and (conflict_project / "still_works.txt").is_file(),
                "冲突时写文件照常",
            )
        finally:
            if conflict_studio is not None:
                stop_studio(conflict_studio)

        # 34) cwd 就是项目根：相对路径读写都落在项目里，仓库根不出现输出
        cwd_project = temp / "cwd_project"
        cwd_project.mkdir()
        (cwd_project / "data.csv").write_text("x,y\n0,1\n1,3\n", encoding="utf-8")
        out_name = "STUDIO_CWD_OUT.csv"
        check(not (ROOT / out_name).exists(), f"仓库根不应预先存在 {out_name}")
        cwd_workflow = {
            "name": "cwd",
            "nodes": [
                {
                    "id": "n1",
                    "plugin": "dataio",
                    "component": "LoadCSV",
                    "config": {"path": "data.csv"},
                    "inputs": {},
                },
                {
                    "id": "n2",
                    "plugin": "dataio",
                    "component": "SaveCSV",
                    "config": {"path": out_name},
                    "inputs": {"data": {"from": "n1", "port": "table"}},
                },
            ],
        }
        cwd_studio = None
        try:
            cwd_studio, cwd_api, _ = start_studio(cwd_project, cwd=ROOT)
            status, _, body = cwd_api.json("/api/run", {"workflow": cwd_workflow})
            check(
                status == 200 and body["ok"] is True,
                f"相对路径工作流成功：{body.get('errors')}",
            )
            check_run_resources(body, "cwd 项目 run")
            check(
                (cwd_project / out_name).is_file(),
                "SaveCSV 相对路径落在项目根",
            )
            check(
                not (ROOT / out_name).exists(),
                "仓库根不应出现输出文件",
            )
        finally:
            if cwd_studio is not None:
                stop_studio(cwd_studio)
            (ROOT / out_name).unlink(missing_ok=True)

        # 35) --port-file：端口能连；正常退出后端口文件被删
        port_project = temp / "port_project"
        port_project.mkdir()
        port_file = temp / "studio.port"
        wrapper = temp / "studio_stop_after_start.py"
        wrapper.write_text(
            "import sys, threading\n"
            "import studio.server as server\n"
            "original = server.StudioServer.serve_forever\n"
            "def serve_forever(self):\n"
            "    threading.Timer(2.0, self.shutdown).start()\n"
            "    return original(self)\n"
            "server.StudioServer.serve_forever = serve_forever\n"
            "sys.exit(server.main(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        wrapper_env = dict(os.environ, PYTHONPATH=str(ROOT))
        wrapper_env.pop("workspace", None)
        wrap = subprocess.Popen(
            [
                sys.executable,
                str(wrapper),
                "--serve",
                str(port_project),
                "--port",
                "0",
                "--port-file",
                str(port_file),
            ],
            cwd=str(ROOT),
            env=wrapper_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10
            while not port_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            check(port_file.is_file(), "--port-file 已写出")
            port_from_file = int(port_file.read_text(encoding="utf-8").strip())
            check(port_open(port_from_file), f"端口文件里的端口 {port_from_file} 可连")
            check(
                wait_health(f"http://127.0.0.1:{port_from_file}", timeout=10)
                is not None,
                "端口文件里的服务 health 正常",
            )
            wrap.wait(timeout=20)
        finally:
            if wrap.poll() is None:
                wrap.kill()
                wrap.wait(timeout=10)
        check(wrap.returncode == 0, f"进程正常退出（exit {wrap.returncode}）")
        check(not port_file.exists(), "正常退出后端口文件已删除")

        # 36) /api/publish：真发 HTTP 到平台；zip = flow.json + 已加载插件的全集
        flow_rel = "flows/publish_demo.flow"
        publish_doc = {
            "name": "publish_demo",
            "nodes": [
                {
                    "id": "n1",
                    "plugin": "dataio",
                    "component": "LoadCSV",
                    "config": {"path": "data.csv"},
                    "inputs": {},
                }
            ],
        }
        publish_path = workspace / flow_rel
        publish_path.parent.mkdir(parents=True, exist_ok=True)
        publish_text = json.dumps(publish_doc, ensure_ascii=False, indent=2)
        publish_path.write_text(publish_text, encoding="utf-8")

        stub, stub_base = start_stub_platform(
            (
                201,
                {
                    "uuid": "11111111-2222-3333-4444-555555555555",
                    "status": "initializing",
                },
            )
        )
        saved_platform = os.environ.get("STUDIO_PLATFORM_URL")
        os.environ["STUDIO_PLATFORM_URL"] = stub_base
        try:
            status, _, body = api.json("/api/publish", {"flow": flow_rel})
            check(
                status == 200
                and body["ok"] is True
                and body["errors"] == []
                and body["uuid"] == "11111111-2222-3333-4444-555555555555"
                and body["status"] == "initializing",
                f"publish 成功时透传平台 201 的 uuid/status：{body}",
            )
            check(len(stub.calls) == 1, f"Studio 真向平台发了一次请求：{len(stub.calls)}")
            path, content_type, raw = stub.calls[0]
            check(
                path == "/api/graphs" and content_type == "application/zip",
                f"平台请求形状：{path} {content_type}",
            )
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                names = archive.namelist()
                check(
                    archive.read("flow.json") == publish_path.read_bytes(),
                    "zip 里的 flow.json 与项目内图文件逐字一致",
                )
                packages = {
                    name.split("/")[1] for name in names if name.startswith("plugins/")
                }
                check(
                    packages
                    == {"dataio", "dataset", "eval", "feature", "ml", "search", "table"},
                    f"zip 打包全部已加载插件（不含 builtin std）：{sorted(packages)}",
                )
                check(
                    "plugins/std/components.py" not in names,
                    "内置 std 不是目录插件，不打进 zip",
                )
                check(
                    all(
                        "__pycache__" not in name and not name.endswith(".pyc")
                        for name in names
                    ),
                    "zip 不含 __pycache__ / .pyc",
                )
                check(all("\\" not in name for name in names), "zip 成员名统一用 /")
                check(
                    archive.read("plugins/dataio/components.py")
                    == (DEFAULT_DIR / "dataio" / "components.py").read_bytes(),
                    "插件文件按目录原样打包",
                )

            # 36a) 启动后新建插件：发布按磁盘重扫，不用 registry 快照
            write_plugin(
                workspace / "plugins",
                "newplug",
                {"__init__.py": "", "components.py": plugin_source("newplug")},
            )
            check(
                "newplug" not in service.registry.plugins,
                "父进程 registry 仍是启动快照（看不到新插件）",
            )
            status, _, body = api.json("/api/publish", {"flow": flow_rel})
            check(
                status == 200 and body["ok"] is True and body["errors"] == [],
                f"启动后新建的插件也能发布：{body}",
            )
            with zipfile.ZipFile(io.BytesIO(stub.calls[-1][2])) as archive:
                names = archive.namelist()
                packages = {
                    name.split("/")[1] for name in names if name.startswith("plugins/")
                }
                check(
                    packages
                    == {
                        "dataio",
                        "dataset",
                        "eval",
                        "feature",
                        "ml",
                        "newplug",
                        "search",
                        "table",
                    },
                    f"发布按磁盘重扫，新插件进包：{sorted(packages)}",
                )
                check(
                    "plugins/newplug/components.py" in names,
                    "新插件源码在 zip 里",
                )

            # 36b) junction / 符号链接不被跟随：不能把插件目录外的文件打进包
            outside = temp / "outside_secret"
            outside.mkdir()
            (outside / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")
            link = workspace / "plugins" / "newplug" / "link"
            if os.name == "nt":
                made = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                check(made.returncode == 0, "应为 junction 用例创建链接")
            else:
                os.symlink(outside, link, target_is_directory=True)
            try:
                status, _, body = api.json("/api/publish", {"flow": flow_rel})
                check(
                    status == 200 and body["ok"] is True,
                    f"插件目录里有链接时仍可发布：{body}",
                )
                with zipfile.ZipFile(io.BytesIO(stub.calls[-1][2])) as archive:
                    linked = [
                        name
                        for name in archive.namelist()
                        if "link" in name or "secret" in name
                    ]
                check(linked == [], f"链接指向的外部文件不能进 zip：{linked}")
            finally:
                if os.name == "nt":
                    os.rmdir(link)
                else:
                    link.unlink()

            # 36c) 大小上限在写入前生效：超限文件不会被先读进内存
            big = workspace / "plugins" / "newplug" / "big.bin"
            big.write_bytes(b"x" * (2 * 1024 * 1024))
            written = []
            original_write = zipfile.ZipFile.write

            def recording_write(
                self, filename, arcname=None, compress_type=None, compresslevel=None
            ):
                written.append(arcname)
                return original_write(self, filename, arcname, compress_type, compresslevel)

            saved_max = publish_module.MAX_ZIP_BYTES
            publish_module.MAX_ZIP_BYTES = 1024 * 1024
            zipfile.ZipFile.write = recording_write
            try:
                status, _, body = api.json("/api/publish", {"flow": flow_rel})
            finally:
                zipfile.ZipFile.write = original_write
                publish_module.MAX_ZIP_BYTES = saved_max
                big.unlink()
            check(
                status == 200
                and body["ok"] is False
                and "超过平台大小上限" in body["errors"][0],
                f"超过上限给明确错误：{body}",
            )
            check(
                all("big.bin" not in str(arcname or "") for arcname in written),
                "超限文件在写入前被拒（没有先读进内存）",
            )

            stub.reply = (409, {"ok": False, "error": "图数量已达上限（16）"})
            status, _, body = api.json("/api/publish", {"flow": flow_rel})
            check(
                status == 200
                and body["ok"] is False
                and body["errors"] == ["图数量已达上限（16）"],
                f"平台错误原文透传成 Studio 的 ok:false：{body}",
            )

            closed_port = free_port()
            os.environ["STUDIO_PLATFORM_URL"] = f"http://127.0.0.1:{closed_port}"
            status, _, body = api.json("/api/publish", {"flow": flow_rel})
            message = body["errors"][0] if body.get("errors") else ""
            check(
                status == 200
                and body["ok"] is False
                and message.startswith("无法连接平台")
                and str(closed_port) in message
                and "Traceback" not in message,
                f"平台未起给可读错误、不透 traceback：{message}",
            )

            status, _, body = api.json("/api/publish", {"flow": "nope.flow"})
            check(
                status == 200
                and body["ok"] is False
                and "图文件不存在" in body["errors"][0],
                f"图文件不存在给明确错误：{body}",
            )
            status, _, body = api.json("/api/publish", {"flow": "../escape.flow"})
            check(
                status == 200 and body["ok"] is False and ".." in body["errors"][0],
                f"越界图路径被拒绝：{body}",
            )
            status, _, body = api.json("/api/publish", {})
            check(
                status == 400 and body["errors"] == ["请求体缺少 flow 字符串"],
                f"缺 flow 回 400：{status} {body}",
            )

            # 36d) 超时/HTTPException：可读错误，不落 500
            saved_urlopen = publish_module.urllib.request.urlopen

            def raise_read_timeout(request, timeout=None):
                raise TimeoutError("timed out")

            publish_module.urllib.request.urlopen = raise_read_timeout
            try:
                body = service.publish(flow_rel)
            finally:
                publish_module.urllib.request.urlopen = saved_urlopen
            check(
                body["ok"] is False and "平台接收超时，结果未知" in body["errors"][0],
                f"读超时说明结果未知：{body}",
            )

            def raise_connect_timeout(request, timeout=None):
                raise urllib.error.URLError(TimeoutError("timed out"))

            publish_module.urllib.request.urlopen = raise_connect_timeout
            try:
                body = service.publish(flow_rel)
            finally:
                publish_module.urllib.request.urlopen = saved_urlopen
            check(
                body["ok"] is False and "平台连接超时，结果未知" in body["errors"][0],
                f"连接超时文案与读超时分开：{body}",
            )

            def raise_bad_status(request, timeout=None):
                raise http.client.BadStatusLine("garbage")

            publish_module.urllib.request.urlopen = raise_bad_status
            try:
                body = service.publish(flow_rel)
            finally:
                publish_module.urllib.request.urlopen = saved_urlopen
            check(
                body["ok"] is False
                and "平台响应异常（BadStatusLine），结果未知" in body["errors"][0],
                f"HTTPException 回 Studio 错误形状而不是 500：{body}",
            )

            # 36e) publish 的 ProjectError 也要脱敏（resolve 的 OSError 可能带绝对路径）
            saved_publish_flow = server_module.publish_flow

            def raise_project_error(project, flow):
                raise ProjectError(f"无法解析路径 {flow!r}：{workspace / 'bad'}")

            server_module.publish_flow = raise_project_error
            try:
                body = service.publish(flow_rel)
            finally:
                server_module.publish_flow = saved_publish_flow
            message = body["errors"][0] if body.get("errors") else ""
            check(
                body["ok"] is False
                and "<project>" in message
                and str(workspace) not in message
                and not re.search(r"[A-Za-z]:[\\/]", message),
                f"publish 的 ProjectError 也过脱敏：{message}",
            )

            for bad in (
                {"ok": True, "errors": []},
                {"ok": True, "errors": [], "uuid": "u"},
                {"ok": True, "errors": [], "uuid": "", "status": "initializing"},
                {"ok": False, "errors": []},
            ):
                try:
                    check_publish(bad)
                except ContractError:
                    pass
                else:
                    raise AssertionError(f"check_publish 应拒绝畸形载荷：{bad}")
            good = {"ok": True, "errors": [], "uuid": "u", "status": "initializing"}
            check(check_publish(good) == good, "check_publish 接受合法载荷")
        finally:
            if saved_platform is None:
                os.environ.pop("STUDIO_PLATFORM_URL", None)
            else:
                os.environ["STUDIO_PLATFORM_URL"] = saved_platform
            stub.shutdown()
            stub.server_close()

        # 37) run 超时：子进程不退时按 RUN_TIMEOUT 收掉并回 ok:false，不挂住 Studio
        timeout_project = temp / "timeout_project"
        timeout_project.mkdir()
        spawned = []

        def slow_spawn(command, cwd):
            del command, cwd
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            spawned.append(process)
            return process

        saved_spawn = runner_module.spawn
        saved_timeout = runner_module.RUN_TIMEOUT
        runner_module.spawn = slow_spawn
        runner_module.RUN_TIMEOUT = 0.5
        try:
            started = time.monotonic()
            timed_out = EngineRunner(str(timeout_project)).execute(
                "run", {"name": "timeout", "nodes": []}
            )
            elapsed = time.monotonic() - started
        finally:
            runner_module.spawn = saved_spawn
            runner_module.RUN_TIMEOUT = saved_timeout
        joined = " | ".join(timed_out["errors"])
        check(
            timed_out["ok"] is False and "超时" in joined,
            f"超时回 ok:false 并说明原因：{joined}",
        )
        check(check_run(timed_out) == timed_out, "超时响应通过 check_run")
        check(elapsed < 3, f"0.5 秒超时没有等子进程睡满 5 秒（{elapsed:.2f}s）")
        check(spawned and spawned[0].poll() is not None, "超时后子进程已退出")

        # 38) 批 3 起不带 --serve 的 `python -m studio` 是 launcher 默认入口，
        # 不再是「退出 1 并提示用 --serve」；该入口由 tests/test_launcher.py 覆盖。
        print("\nALL OK")
        return 0
    finally:
        os.environ.pop("workspace", None)
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        shutil.rmtree(temp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
