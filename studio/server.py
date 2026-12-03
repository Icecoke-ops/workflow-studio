"""本地 Web API：一个进程服务一个项目根。

    python -m studio --serve DIR [--port 0] [--port-file PATH] [--launcher URL] [-e KEY=VALUE ...]

只监听 127.0.0.1；插件 = 引擎自带的 plugins/ + 项目根下的 plugins/。
启动后进程工作目录切到项目根，``/api/run`` 与调试子进程里的相对路径口径一致。
``/api/validate`` 与 ``/api/run`` 也在子进程里跑（见 :mod:`studio.runner`）：工作流
崩溃或吃内存带不走 Studio，每次 run 的 CPU/峰值内存随响应返回；同一项目内 run 串行。
分层：:class:`EngineService` 只做业务（registry / project -> 契约载荷），
:class:`StudioHandler` 只做 HTTP 路由/序列化/静态文件。
业务载荷形状由 :mod:`studio.contract` 的 ``check_*`` 强制。

接口：
    GET  /api/health      引擎版本与插件/组件数量
    GET  /api/plugins     插件、类型、组件及端口 schema
    GET  /api/project     项目根、启动参数与插件加载概况
    GET  /api/tree        列项目内一层目录（?path=）
    GET  /api/file        读项目内文本文件（?path=）
    GET  /api/stat        查项目内文件版本（?path=）
    POST /api/validate    校验工作流
    POST /api/run         校验并执行工作流
    POST /api/publish     把当前图与插件打包发布到运行平台
    POST /api/file        写入文本文件 {path, text}
    POST /api/mkdir       新建目录 {path}
    POST /api/rename      同目录重命名 {path, new_name}
    POST /api/delete      删除文件或空目录 {path}
    POST /api/debug/start 起调试子进程（WebSocket 由 hooks/http_debug 提供）
    POST /api/debug/stop  停止调试子进程
    GET  /                前端页面（studio/web/index.html）
    GET  /static/<file>   前端静态资源
"""

import argparse
import errno
import mimetypes
import os
import sys
import threading
import time
import traceback
import urllib.request
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from engine import __version__ as ENGINE_VERSION
from engine import env as env_mod
from engine.errors import WorkflowError
from engine.loader import DEFAULT_DIR
from engine.registry import Registry
from engine.typeid import qualify

from . import BIND_FAILED_EXIT, __version__
from ._http import HTML_TYPE, StudioHTTPHandler, fail, query_path
from .contract import (
    ApiService,
    ContractError,
    check_debug_start,
    check_debug_stop,
    check_file,
    check_health,
    check_path_result,
    check_plugins,
    check_project,
    check_publish,
    check_run,
    check_stat,
    check_tree,
    check_validate,
    check_write_file,
)
from .debug import DebugManager
from .project import Project, ProjectError
from .publish import PublishError, publish as publish_flow
from .runner import EngineRunner
from .sanitize import sanitize

__all__ = ["EngineService", "StudioServer", "main"]

WEB_DIR = Path(__file__).resolve().parent / "web"
HINT_TEXT = "请先运行 python tools/build_web.py 构建前端"


# ---- 业务层 ----

class EngineService(ApiService):
    """基于 engine 注册表的业务实现，不碰任何 HTTP 细节。"""

    def __init__(
        self, registry, *, project, runner=None, launcher=None, load_errors=()
    ):
        self.registry = registry
        self._project = project
        self._runner = runner or EngineRunner(project.root)
        self.launcher = launcher
        self.load_errors = list(load_errors)
        # 同一项目同一时刻只跑一个工作流：无上限并发会按次吃几百 MB 内存
        self._run_lock = threading.Lock()

    def health(self):
        registry = self.registry
        return {
            "ok": True,
            "engine": ENGINE_VERSION,
            "plugins": len(registry.plugins) if registry else 0,
            "components": len(registry.components) if registry else 0,
        }

    def plugins(self):
        if self.registry is None:
            return {"plugins": []}
        registry = self.registry
        plugins = []
        for info in registry.plugins.values():
            components = [
                _component_payload(registry, entry)
                for (plugin, _), entry in registry.components.items()
                if plugin == info.name
            ]
            plugins.append(
                {
                    "name": info.name,
                    "version": info.version,
                    "title": info.title,
                    "types": [
                        {"id": qualify(info.name, info.version, short), "desc": str(desc)}
                        for short, desc in info.types.items()
                    ],
                    "components": components,
                }
            )
        return {"plugins": plugins}

    def validate(self, workflow):
        if self.registry is None:
            return _failed(self.load_errors, str(self._project.root))
        return self._runner.execute("validate", workflow)

    def run(self, workflow):
        if self.registry is None:
            return {
                **_failed(self.load_errors, str(self._project.root)),
                "nodes": [],
                "resources": None,
            }
        with self._run_lock:
            return self._runner.execute("run", workflow)

    def publish(self, flow):
        root = str(self._project.root)
        try:
            meta = publish_flow(self._project, flow)
        except (PublishError, ProjectError) as exc:
            return check_publish(fail([sanitize(str(exc), root)]))
        return check_publish({"ok": True, "errors": [], **meta})

    # -- 项目与文件 ------------------------------------------------------
    def project(self):
        root = str(self._project.root)
        plugins = {"global": 0, "project": 0}
        skipped = []
        if self.registry is None:
            errors = [sanitize(item, root) for item in self.load_errors]
        else:
            errors = []
            for info in self.registry.plugins.values():
                source = _plugin_source(info)
                if source is not None:
                    plugins[source] += 1
            skipped = [
                {
                    **item,
                    "reason": sanitize(str(item.get("reason", "")), root),
                    "source": _skipped_source(item),
                }
                for item in self.registry.skipped
            ]
        return check_project(
            {
                "ok": not errors,
                "root": root,
                "name": self._project.name,
                "launcher": self.launcher,
                "plugins": plugins,
                "skipped": skipped,
                "errors": errors,
            }
        )

    def tree(self, path):
        return check_tree(self._project.list_dir(path))

    def read_file(self, path):
        return check_file(self._project.read_text(path))

    def stat_file(self, path):
        return check_stat(self._project.stat_file(path))

    def write_file(self, path, text):
        return check_write_file(self._project.write_text(path, text))

    def mkdir(self, path):
        return check_path_result(self._project.mkdir(path), "mkdir")

    def rename(self, path, new_name):
        return check_path_result(self._project.rename(path, new_name), "rename")

    def delete(self, path):
        return check_path_result(self._project.delete(path), "delete")


def _failed(errors, project_root):
    """注册表没起来时的业务失败信封；错误文本同样要脱敏。"""
    return {
        "ok": False,
        "errors": [sanitize(item, project_root) for item in errors],
        "warnings": [],
        "order": [],
    }


def _plugin_source(info):
    """插件来自全局 plugins/ 还是项目 plugins/；内置 std 不是目录里的插件。

    以物理目录判定：先认全局 DEFAULT_DIR（项目根就是仓库根、或项目 plugins/
    是指向它的 junction 时，同一个目录都算 global），其余目录算 project。
    """
    if info.source == "<builtin>":
        return None
    return "global" if _same_dir(Path(info.source).parent, DEFAULT_DIR) else "project"


def _skipped_source(item):
    return "global" if _same_dir(Path(item["path"]).parent, DEFAULT_DIR) else "project"


def _same_dir(left, right):
    key = lambda path: os.path.normcase(str(Path(path).resolve()))  # noqa: E731
    return key(left) == key(right)


def _component_payload(registry, entry):
    return {
        "name": entry.name,
        "title": entry.title,
        "desc": entry.desc,
        "config_schema": entry.config_schema,
        "input_schema": {
            port: {
                "types": list(spec["types"]),
                "type_labels": [registry.short_type(t) for t in spec["types"]],
                "required": spec.get("required", True),
                "title": spec.get("title", ""),
                "desc": spec.get("desc", ""),
            }
            for port, spec in entry.input_schema.items()
        },
        "output_schema": {
            port: {
                "type": spec["type"],
                "type_label": registry.short_type(spec["type"]),
                "title": spec.get("title", ""),
                "desc": spec.get("desc", ""),
            }
            for port, spec in entry.output_schema.items()
        },
    }


# ---- 传输层 ----

class StudioServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 的 SO_REUSEADDR 允许同端口重复监听；用它默认的独占行为挡住第二次启动
    allow_reuse_address = os.name != "nt"

    def __init__(self, address, service, web_dir=WEB_DIR, debug=None):
        self.service = service
        self.debug = debug if debug is not None else DebugManager()
        self.web_dir = Path(web_dir).resolve()
        super().__init__(address, StudioHandler)

    def server_close(self):
        self.debug.shutdown()
        super().server_close()


class StudioHandler(StudioHTTPHandler):
    server_version = f"Studio/{__version__}"
    max_body = 16 * 1024 * 1024  # 16 MiB

    # -- 路由 ------------------------------------------------------------
    def _handle_get(self):
        url = urlsplit(self.path)
        path = url.path
        service = self.server.service
        if path == "/api/health":
            self._send_json(HTTPStatus.OK, check_health(service.health()))
        elif path == "/api/plugins":
            self._send_json(HTTPStatus.OK, check_plugins(service.plugins()))
        elif path == "/api/project":
            self._send_json(HTTPStatus.OK, service.project())
        elif path == "/api/tree":
            self._send_json(HTTPStatus.OK, service.tree(query_path(url, "")))
        elif path == "/api/file":
            rel = query_path(url, None)
            if rel is None:
                self._bad_request("缺少 path 查询参数")
                return
            self._send_json(HTTPStatus.OK, service.read_file(rel))
        elif path == "/api/stat":
            rel = query_path(url, None)
            if rel is None:
                self._bad_request("缺少 path 查询参数")
                return
            self._send_json(HTTPStatus.OK, service.stat_file(rel))
        elif path == "/":
            self._serve_index()
        elif path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
        else:
            self._not_found(path)

    def _handle_post(self):
        path = urlsplit(self.path).path
        if path not in (
            "/api/validate",
            "/api/run",
            "/api/publish",
            "/api/debug/start",
            "/api/debug/stop",
            "/api/file",
            "/api/mkdir",
            "/api/rename",
            "/api/delete",
        ):
            self._not_found(path)
            return

        payload = self._read_json()
        if payload is None:
            return
        service = self.server.service

        if path == "/api/file":
            rel = self._string_field(payload, "path")
            if rel is None:
                return
            text = payload.get("text")
            if not isinstance(text, str):
                self._bad_request("请求体缺少 text 字符串")
                return
            self._send_json(HTTPStatus.OK, service.write_file(rel, text))
            return

        if path == "/api/mkdir":
            rel = self._string_field(payload, "path")
            if rel is None:
                return
            self._send_json(HTTPStatus.OK, service.mkdir(rel))
            return

        if path == "/api/rename":
            rel = self._string_field(payload, "path")
            if rel is None:
                return
            new_name = self._string_field(payload, "new_name")
            if new_name is None:
                return
            self._send_json(HTTPStatus.OK, service.rename(rel, new_name))
            return

        if path == "/api/delete":
            rel = self._string_field(payload, "path")
            if rel is None:
                return
            self._send_json(HTTPStatus.OK, service.delete(rel))
            return

        if path == "/api/publish":
            flow = self._string_field(payload, "flow")
            if flow is None:
                return
            self._send_json(HTTPStatus.OK, service.publish(flow))
            return

        if path == "/api/debug/stop":
            session = self._string_field(payload, "session")
            if session is None:
                return
            self._send_json(
                HTTPStatus.OK, check_debug_stop(self.server.debug.stop(session))
            )
            return

        workflow = payload.get("workflow")
        if not isinstance(workflow, dict):
            self._bad_request("请求体缺少 workflow 对象")
            return

        if path == "/api/debug/start":
            self._send_json(
                HTTPStatus.OK, check_debug_start(self.server.debug.start(workflow))
            )
            return

        if path == "/api/validate":
            self._send_json(HTTPStatus.OK, check_validate(service.validate(workflow)))
        else:
            self._send_json(HTTPStatus.OK, check_run(service.run(workflow)))

    # -- 错误 ------------------------------------------------------------
    def _on_error(self, exc):
        if isinstance(exc, ProjectError):
            self._send_json(HTTPStatus.OK, fail([str(exc)]))
        elif isinstance(exc, ContractError):
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, fail([str(exc)]))
        else:
            traceback.print_exc()
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR, fail(["服务器内部错误"])
            )

    # -- 静态资源 --------------------------------------------------------
    def _send_file(self, path):
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in (
            "application/javascript",
            "application/json",
            "image/svg+xml",
        ):
            ctype += "; charset=utf-8"
        self._send_body(HTTPStatus.OK, ctype, path.read_bytes())

    def _serve_index(self):
        index = self.server.web_dir / "index.html"
        if index.is_file():
            self._send_file(index)
            return
        body = (
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            "<title>前端未构建</title>"
            '<body style="font-family:system-ui,-apple-system,\'Segoe UI\',sans-serif;'
            "max-width:36em;margin:16vh auto;padding:0 1.5em;line-height:1.8;color:#1f2328\">"
            '<h1 style="font-size:1.5em">前端还没有构建</h1>'
            f"<p>{HINT_TEXT}。</p>"
            '<p>API 已经可用，可以先看 <a href="/api/health">/api/health</a>。</p>'
            "</body></html>"
        ).encode("utf-8")
        self._send_body(HTTPStatus.OK, HTML_TYPE, body)

    def _serve_static(self, rel):
        rel = unquote(rel)
        try:
            target = (self.server.web_dir / rel).resolve()
        except (OSError, ValueError):
            self._not_found("/static/" + rel)
            return
        if not target.is_relative_to(self.server.web_dir) or not target.is_file():
            self._not_found("/static/" + rel)
            return
        self._send_file(target)


# ---- 启动 ----

WATCH_INTERVAL = 5.0
WATCH_FAILURES = 3
WATCH_TIMEOUT = 2.0


def _watch_launcher(server, launcher_url):
    """launcher 连续 3 次不可达就让 serve_forever 返回：父进程被强杀时不留孤儿。"""
    url = launcher_url.rstrip("/") + "/api/health"
    failures = 0
    while failures < WATCH_FAILURES:
        time.sleep(WATCH_INTERVAL)
        try:
            with urllib.request.urlopen(url, timeout=WATCH_TIMEOUT) as response:
                response.read()
            failures = 0
        except Exception:  # 读不全（IncompleteRead）等也算一次失败，不能让线程死掉
            traceback.print_exc()
            failures += 1
    server.shutdown()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="studio", description=f"数据分析工作流本地 Web API v{__version__}"
    )
    parser.add_argument(
        "--serve",
        required=True,
        metavar="DIR",
        help="项目根目录（一个进程只服务一个项目，只监听 127.0.0.1）",
    )
    parser.add_argument(
        "--port", type=int, default=0, help="监听端口（默认 0，随机分配）"
    )
    parser.add_argument(
        "--port-file",
        default=None,
        metavar="PATH",
        help="绑定成功后把实际端口写进该文件，退出时删掉",
    )
    parser.add_argument(
        "--launcher",
        default=None,
        metavar="URL",
        help="落地页地址（可选，原样回给前端）",
    )
    parser.add_argument(
        "-e",
        "--env",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help="注入环境变量，可重复指定（优先级高于工作流 env）",
    )
    args = parser.parse_args(argv)

    try:
        env_mod.parse_pairs(args.env or [])  # 只校验；值经 passthrough 传给子进程
    except ValueError as exc:
        print(f"[环境变量不合法] {exc}", file=sys.stderr)
        return 1

    try:
        project = Project(args.serve)
    except ProjectError as exc:
        print(f"[项目不可用] {exc}", file=sys.stderr)
        return 1
    # --port-file 相对启动目录：chdir 之前先定死绝对路径
    port_file = Path(args.port_file).resolve() if args.port_file else None
    # 进程 cwd 就是项目根：/api/run 与调试子进程里的相对路径落到同一个地方
    try:
        os.chdir(project.root)
    except OSError as exc:
        print(f"[项目不可用] 无法进入项目目录 {project.root}：{exc}", file=sys.stderr)
        return 1

    plugin_dir = project.root / "plugins"
    dirs = [DEFAULT_DIR] + ([plugin_dir] if plugin_dir.is_dir() else [])
    try:
        registry = Registry().load(*dirs, strict=False)
        load_errors = []
    except WorkflowError as exc:
        registry = None
        load_errors = [str(exc)]

    passthrough = []
    for pair in args.env or []:
        passthrough += ["-e", pair]
    # 调试会话长生命周期，插件目录 start 时定格；run/validate 每次重扫（见 runner）
    debug_args = []
    if plugin_dir.is_dir():
        debug_args += ["--plugins-dir", str(plugin_dir)]
    runner = EngineRunner(project.root, extra_args=passthrough)
    debug = DebugManager(
        extra_args=debug_args + passthrough, workspace=str(project.root)
    )

    try:
        server = StudioServer(
            ("127.0.0.1", args.port),
            EngineService(
                registry,
                project=project,
                runner=runner,
                launcher=args.launcher,
                load_errors=load_errors,
            ),
            debug=debug,
        )
    except OSError as exc:
        print(f"[启动失败] 无法监听 127.0.0.1:{args.port}：{exc}", file=sys.stderr)
        # 只有「端口已被占用」值得 launcher 重试；EMFILE/EACCES 等立刻失败
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
            return BIND_FAILED_EXIT
        return 1

    _, port = server.server_address[:2]
    if port_file is not None:
        try:
            port_file.write_text(f"{port}\n", encoding="utf-8")
        except OSError as exc:
            print(f"[端口文件写入失败] {port_file}：{exc}", file=sys.stderr)
            server.server_close()
            try:
                port_file.unlink(missing_ok=True)
            except OSError:
                pass
            return 1

    if registry is None:
        print(f"[studio] 插件加载失败：{load_errors[0]}", file=sys.stderr, flush=True)
    else:
        print(
            f"[studio] 引擎 v{ENGINE_VERSION}，"
            f"{len(registry.plugins)} 个插件 / {len(registry.components)} 个组件",
            flush=True,
        )
    print(
        f"[studio] 项目 {project.root} → http://127.0.0.1:{port}/ （Ctrl+C 停止）",
        flush=True,
    )
    if args.launcher:
        threading.Thread(
            target=_watch_launcher, args=(server, args.launcher), daemon=True
        ).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if port_file is not None:
            try:
                port_file.unlink(missing_ok=True)
            except OSError:
                pass
    print("[studio] 已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
