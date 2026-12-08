"""HTTP 层：IP 白名单、图 API、静态文件与服务生命周期。

所有错误统一返回 ``{"ok": false, "error": "..."}``，文案不带宿主机路径。
同一张图的 run 由 manager 的锁串行排队，HTTP 并发不会绕过它。
列表与详情都带 ``error`` / ``last_result`` / ``run`` 三个摘要字段（``run`` 是方案 A
的进程层状态与资源，七个键；运行中的 ``elapsed_ms`` 现算）：列表一轮一个请求就能
显示「最近一次结果/耗时/运行状态/失败原文」，不必逐张拉详情。两者取自同一份内存
状态、同一个 :meth:`Manager.run_info`，只有详情接口的组装方式保持原样。
运行记录与图定义是只读派生数据：运行记录经 ``wfplatform.runs`` 读
``<RUNS_DIR>/<uuid>/<run_id>.json``（目录/排序/游标都在那里），
``flow`` 直接回磁盘上的 flow.json，都不碰 manager 的状态。

**读出口脱敏两层**：路由侧精修（``/runs``、``/flow`` 知道图目录与工作区，能给
``<graph>`` / ``<workspace>``）→ ``_json()`` 对所有 ``/api`` 响应按通用规则再兜一遍
（``<studio>`` / ``<home>`` / ``<path>``）。词表只有一份（:mod:`wfplatform.redact`），
脱敏幂等，所以两层不会互相降级；表在 :data:`wfplatform.routes.API_ROUTES`，派发就按
它来，不会出现“这个接口过了那个没过”。
"""

import json
import mimetypes
import os
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import config, redact, routes, runs
from .manager import GraphTimeout, ManagerError, NotFound
from .store import FLOW, normalize_uuid

WEB_DIR = Path(__file__).resolve().parent / "web"
JSON_TYPE = "application/json; charset=utf-8"
_MAX_BODY_CHUNK = 1 << 20
_RUNS_LIMIT_DEFAULT = 50
_RUNS_LIMIT_MAX = 200


class PlatformServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 的 SO_REUSEADDR 允许两进程绑同一端口（两个实例会共享 DATA_DIR，
    # 请求落到谁不确定）；只有 POSIX 的语义才是「重启后立刻复用」。
    allow_reuse_address = os.name != "nt"


class PlatformHandler(BaseHTTPRequestHandler):
    server_version = "workflow-platform/1.0"

    # -- 路由 ------------------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        self._reject(405, "不支持的请求方法")

    def do_PATCH(self):
        self._reject(405, "不支持的请求方法")

    def do_OPTIONS(self):
        self._reject(405, "不支持的请求方法")

    def _dispatch(self, method):
        if not config.ip_allowed(self.client_address[0]):
            self._reject(403, "来源 IP 不在白名单")
            return
        try:
            path = unquote(urlsplit(self.path).path)
            if path == "/api" or path.startswith("/api/"):
                self._api(method, path)
            else:
                self._static(method, path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # 内部异常不回显细节，也不打宿主机路径
            print(f"[平台] 请求处理异常：{type(exc).__name__}", file=sys.stderr)
            self._reject(500, "服务器内部错误")

    def _api(self, method, path):
        """按 :data:`wfplatform.routes.API_ROUTES` 派发：清单就是实现。"""
        hit = routes.match(method, path)
        if not hit.allowed:
            return self._reject(404, "接口不存在")
        if hit.action is None:
            return self._reject(405, "不支持的请求方法")
        return getattr(self, "_" + hit.action)(**hit.params)

    # -- API -------------------------------------------------------------
    def _list_graphs(self):
        """列表：每条七键全带（与详情同样的 ``error`` / ``last_result`` / ``run``）。

        三个摘要字段与详情同源：``error`` / ``last_result`` 来自同一个 ``_Graph``
        内存状态，``run`` 直接调同一个 :meth:`Manager.run_info`（运行中的
        ``elapsed_ms`` 由它现算，不缓存旧值）。逐个取只是内存读：不为列表启动或
        等待任何东西，也不去抢图的 run 锁，所以运行中的图照样立刻返回。

        ``status != "error"`` 时 ``error`` 一律 ``None``（不让上一次的失败原文
        留在 ready 的图上）；没跑过时 ``last_result`` 是 ``None``，形状让前端不必
        分支判断。图的个数不变：万一是列表快照之后被删掉的图，按「已经不存在」
        跳过，而不是回一条半截数据。

        图名按脱敏裁定原样返回：``_raw_name`` 把 ``name`` 标成 ``redact.Raw``，
        统一出口不会再动它。
        """
        graphs = []
        for item in self.server.manager.list():
            try:
                run = self.server.manager.run_info(item["uuid"])
            except NotFound:  # 快照后被删：当作不存在
                continue
            graphs.append(
                _raw_name(
                    {
                        "uuid": item["uuid"],
                        "name": item["name"],
                        "created_at": item["created_at"],
                        "status": item["status"],
                        "error": item.get("error") if item["status"] == "error" else None,
                        "last_result": item.get("last_result"),
                        "run": run,
                    }
                )
            )
        self._json(200, graphs)

    def _create_graph(self):
        length = self.headers.get("Content-Length")
        if length is None:
            return self._reject(411, "缺少 Content-Length")
        try:
            size = int(length)
        except ValueError:
            return self._reject(400, "Content-Length 不合法")
        if size <= 0:
            return self._reject(400, "请求体为空")
        if size > config.MAX_ZIP_BYTES:
            return self._reject(
                413, f"图包超过大小上限（{config.MAX_ZIP_BYTES} 字节）"
            )
        body = self._read_body(size)
        if body is None:
            return self._reject(400, "请求体不完整")
        with tempfile.TemporaryDirectory(
            prefix="wfplatform-upload-", ignore_cleanup_errors=True
        ) as folder:
            path = Path(folder) / "graph.zip"
            path.write_bytes(body)
            try:
                meta = self.server.manager.submit(path)
            except ManagerError as exc:
                return self._reject(400, str(exc))
        self._json(201, {"uuid": meta["uuid"], "status": meta["status"]})

    def _get_graph(self, graph_uuid):
        try:
            meta = self.server.manager.get(graph_uuid)
            run = self.server.manager.run_info(graph_uuid)
        except NotFound as exc:
            return self._reject(404, str(exc))
        self._json(
            200,
            _raw_name(
                {
                    "uuid": meta["uuid"],
                    "name": meta["name"],
                    "created_at": meta["created_at"],
                    "status": meta["status"],
                    "error": meta.get("error"),
                    "last_result": meta.get("last_result"),
                    "run": run,
                }
            ),
        )

    def _run_graph(self, graph_uuid):
        try:
            result = self.server.manager.run(graph_uuid)
        except NotFound as exc:
            return self._reject(404, str(exc))
        except GraphTimeout as exc:
            # 执行超时是 409 里唯一带机器可读 code 的情况：同一个状态码还承载
            # 「图未就绪」「图正在初始化」等，光看 409 当不了判据。
            return self._reject(409, str(exc), code="run_timeout")
        except ManagerError as exc:
            return self._reject(409, str(exc))
        response = {"uuid": normalize_uuid(graph_uuid) or graph_uuid}
        response.update(result)
        self._json(200, _fit_response(response))

    def _init_graph(self, graph_uuid):
        try:
            meta = self.server.manager.reinit(graph_uuid)
        except NotFound as exc:
            return self._reject(404, str(exc))
        except ManagerError as exc:
            return self._reject(409, str(exc))
        self._json(200, _raw_name(meta))

    def _delete_graph(self, graph_uuid):
        try:
            self.server.manager.delete(graph_uuid)
        except NotFound as exc:
            return self._reject(404, str(exc))
        except ManagerError as exc:
            return self._reject(500, str(exc))
        self._json(200, {"ok": True})

    # -- 运行记录（只读派生数据，与图本身分开） --------------------------
    def _list_runs(self, graph_uuid):
        """新到旧；目录不存在即空数组，坏文件跳过，不因为一条坏记录 500。

        排序、游标、摘要字段都在 :mod:`wfplatform.runs`（与 manager 的 retention
        共用同一个读取口径）；这里只负责 limit 参数、图是否存在，以及把图目录 /
        工作区前缀一并抹成相对路径的读出口脱敏。
        """
        if not self._require_graph(graph_uuid):
            return
        query = parse_qs(urlsplit(self.path).query)
        limit = _run_limit((query.get("limit") or [""])[0])
        if limit is None:
            return self._reject(400, "limit 必须是正整数")
        before = (query.get("before") or [""])[0]
        directory = _runs_dir(graph_uuid)
        if directory is None:
            return self._json(200, [])
        scrub = self._refined_scrub(graph_uuid)
        self._json(200, runs.summaries(directory, limit, before, scrub=scrub))

    def _get_run(self, graph_uuid, run_id):
        """单条完整记录；未知、坏文件、``run_id`` 不合形一律 404。"""
        if not self._require_graph(graph_uuid):
            return
        record = None
        directory = _runs_dir(graph_uuid)
        if directory is not None:
            scrub = self._refined_scrub(graph_uuid)
            record = runs.find(directory, run_id, scrub=scrub)
        if record is None:
            return self._reject(404, "没有这条运行记录")
        self._json(200, record)

    def _clear_runs(self, graph_uuid):
        """清空该图的运行记录：只删记录文件，目录与图都留着。"""
        if not self._require_graph(graph_uuid):
            return
        directory = _runs_dir(graph_uuid)
        failed = False
        if directory is not None and directory.is_dir():
            for path in directory.glob("*.json"):
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                except OSError:
                    failed = True
        if failed:  # 部分没删掉就说清楚，不假装清完了
            return self._reject(500, "运行记录删除失败")
        self._json(200, {"ok": True})

    # -- 图定义（静态大对象，与状态轮询分开） ----------------------------
    def _get_flow(self, graph_uuid):
        """图定义本体：与 ``/runs`` 同一个读出口脱敏（词表在 :mod:`wfplatform.redact`）。

        ``flow.json`` 里可能写着插件目录、``env`` 里的路径、节点 ``config`` 里的
        数据文件路径，所以只换字符串里的路径片段；键名、数字、布尔与 ``null`` 不动，
        节点 / 连线 / ``env`` 键集保持原样。

        脱敏失败不许把 ``/flow`` 弄挂：退回未脱敏原文（与改动前一致）并记一条
        平台日志——图定义是只读派生数据，能读出来比干净更重要。
        """
        if not self._require_graph(graph_uuid):
            return
        directory = self.server.manager.store.graph_dir(graph_uuid)
        if directory is None:
            return self._reject(404, "图不存在")
        try:
            data = (directory / FLOW).read_bytes()
        except FileNotFoundError:
            return self._reject(404, "图定义不存在")
        except OSError:
            return self._reject(500, "图定义读取失败")
        try:
            flow = json.loads(data.decode("utf-8-sig"))
        except ValueError:  # 含 UnicodeDecodeError
            return self._reject(500, "图定义不是合法的 JSON")
        flow = _raw_name(flow)  # 图名先标住：脱敏只换字符串里的路径片段
        base_dir, workspace = _scrub_roots(self.server.manager, graph_uuid)
        try:
            flow = redact.scrub_json(flow, redact.redactor(base_dir, workspace))
        except Exception as exc:  # 精修失败只降级：统一出口还会按通用规则再兜一次
            self.log_message(
                "[平台] /flow 精修脱敏失败，已退回原样：%s", type(exc).__name__
            )
        self._json(200, flow)

    def _require_graph(self, graph_uuid):
        """与详情接口一致：未知 UUID 回 404；返回 False 表示已回响应。"""
        try:
            self.server.manager.get(graph_uuid)
        except NotFound as exc:
            self._reject(404, str(exc))
            return False
        return True

    # -- 静态文件 --------------------------------------------------------
    def _static(self, method, path):
        if method not in ("GET", "HEAD"):
            return self._reject(405, "不支持的请求方法")
        target = _static_target(path)
        if target is None:
            return self._reject(404, "文件不存在")
        try:
            data = target.read_bytes()
        except OSError:
            return self._reject(404, "文件不存在")
        try:
            self.send_response(200)
            self.send_header(
                "Content-Type",
                mimetypes.guess_type(target.name)[0] or "application/octet-stream",
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(data)
        except OSError:
            pass

    # -- 工具 ------------------------------------------------------------
    def _read_body(self, size):
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, _MAX_BODY_CHUNK))
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _json(self, status, payload):
        body = json.dumps(self._scrub(payload), ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", JSON_TYPE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass

    def _scrub(self, payload):
        """统一读出口兜底：所有 ``/api`` 响应序列化前都过一遍脱敏词表。

        路由侧先做精修（``/runs``、``/flow`` 知道图目录与工作区，能给出
        ``<graph>`` / ``<workspace>``），这里只补通用规则（仓库根 ``<studio>``、
        主目录 ``<home>``、其余盘符 / UNC → ``<path>``）。脱敏是幂等的：占位符里
        没有路径特征，第二遍不动第一遍的成果，``<workspace>/data.csv`` 不会被
        降级成 ``<path>``。只换字符串值，键名 / 数字 / 布尔 / ``null`` 不动。

        脱敏出错一律降级：原样返回 + 一条平台日志，绝不因为脱敏把接口弄挂。
        """
        try:
            return redact.scrub_json(payload)
        except Exception as exc:
            self.log_message("[平台] 响应脱敏失败，已原样返回：%s", type(exc).__name__)
            return payload

    def _refined_scrub(self, graph_uuid):
        """路由侧精修脱敏：绑好这张图的目录与工作区，给 ``/runs`` 两个接口用。

        只有这两个路由知道 ``<graph>`` / ``<workspace>`` 指哪儿；统一出口只有通用
        规则，所以精修必须先在这里做，否则列表里的路径会被降级成 ``<path>``。
        单个字符串脱敏失败只丢精修（返回原文），不让整个列表 / 详情 500。
        """
        base_dir, workspace = _scrub_roots(self.server.manager, graph_uuid)
        refine = redact.redactor(base_dir, workspace)

        def scrub(text):
            try:
                return refine(text)
            except Exception as exc:
                self.log_message(
                    "[平台] 运行记录脱敏失败，该字符串原样返回：%s", type(exc).__name__
                )
                return text

        return scrub

    def _reject(self, status, message, code=None):
        """错误响应：给 ``code`` 时才多一个机器可读的键，没给时形状与原来逐字节一致。"""
        body = {"ok": False, "error": message}
        if code is not None:
            body["code"] = code
        self._json(status, body)


def _runs_dir(graph_uuid):
    """该图的运行记录目录 ``<RUNS_DIR>/<uuid>``；UUID 不合法返回 None。

    路径只由 :func:`wfplatform.runs.dir_for` 算（与 manager 的 retention 同一处），
    这里不重复拼目录。
    """
    key = normalize_uuid(graph_uuid)
    return None if key is None else runs.dir_for(key)


def _scrub_roots(manager, graph_uuid):
    """脱敏用的两个前缀：图目录与工作区（与 manager 出口兜底同源）。"""
    return manager.store.graph_dir(graph_uuid), manager.store.workspace_dir(graph_uuid)


def _raw_name(payload):
    """把 ``name`` 标成“别再脱敏”：图名是用户写的数据，按裁定原样返回。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
        return payload
    marked = dict(payload)
    marked["name"] = redact.Raw(payload["name"])
    return marked


def _run_limit(value):
    """limit 默认 50、上限 200；非正整数返回 None。"""
    if value == "":
        return _RUNS_LIMIT_DEFAULT
    try:
        limit = int(value)
    except ValueError:
        return None
    if limit < 1:
        return None
    return min(limit, _RUNS_LIMIT_MAX)


def _static_target(path):
    """把 URL 路径映射到 wfplatform/web 下的文件；越界或可疑路径返回 None。"""
    relative = (path or "/").lstrip("/") or "index.html"
    if "\x00" in relative:
        return None
    parts = [part for part in relative.replace("\\", "/").split("/") if part]
    if not parts or any(part == ".." or ":" in part for part in parts):
        return None
    target = WEB_DIR.joinpath(*parts).resolve()
    if target != WEB_DIR and WEB_DIR not in target.parents:
        return None
    if target.is_dir():
        target = target / "index.html"
    return target if target.is_file() else None


def _json_size(payload):
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _fit_response(response):
    """wire 硬上限：组装封套后按 config.RESULT_MAX_BYTES 截断，形状不变。

    先算一次整份大小；每个节点清 outputs 只重算该节点自身，
    避免“每清一个节点就 dumps 整份响应”的 O(n²)。
    """
    limit = config.RESULT_MAX_BYTES
    size = _json_size(response)
    if size <= limit:
        return response
    response["truncated"] = True
    size = _json_size(response)
    for node in reversed(response.get("nodes") or []):
        if size <= limit:
            break
        if not node.get("outputs"):
            continue
        before = _json_size(node)
        node["outputs"] = {}
        node["truncated"] = True
        size -= before - _json_size(node)
    if size > limit:
        response["errors"] = list(response.get("errors") or [])[:5]
        response["order"] = []
        response["nodes"] = []
        size = _json_size(response)
    if size > limit:
        response = {
            "uuid": response.get("uuid"),
            "ok": bool(response.get("ok")),
            "errors": ["结果过大，已截断"],
            "order": [],
            "nodes": [],
            "truncated": True,
        }
    return response


def serve(manager):
    """阻塞服务直到 Ctrl+C；退出时先停子进程，再关监听。"""
    server = PlatformServer((config.HOST, config.PORT), PlatformHandler)
    server.manager = manager
    print(
        f"[平台] 服务已启动：http://{config.HOST}:{server.server_address[1]}",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.close()  # 先停所有子进程：进行中的 run 立即失败，不拖住关停
        server.server_close()
        print("[平台] 服务已停止", file=sys.stderr)
