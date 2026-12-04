"""HTTP 层：IP 白名单、图 API、静态文件与服务生命周期。

所有错误统一返回 ``{"ok": false, "error": "..."}``，文案不带宿主机路径。
同一张图的 run 由 manager 的锁串行排队，HTTP 并发不会绕过它。
运行记录与图定义是只读派生数据：``runs`` 读 ``config.RUNS_DIR/<uuid>/<run_id>.json``，
``flow`` 直接回磁盘上的 flow.json，都不碰 manager 的状态；两者都在读出口脱敏。
"""

import json
import mimetypes
import os
import re
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import config
from .manager import ManagerError, NotFound
from .store import FLOW, normalize_uuid
from .worker import scrub

WEB_DIR = Path(__file__).resolve().parent / "web"
JSON_TYPE = "application/json; charset=utf-8"
_MAX_BODY_CHUNK = 1 << 20
_RUNS_LIMIT_DEFAULT = 50
_RUNS_LIMIT_MAX = 200
_RUN_ID_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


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
        if path == "/api/graphs":
            if method == "GET":
                return self._list_graphs()
            if method == "POST":
                return self._create_graph()
            return self._reject(405, "不支持的请求方法")
        prefix = "/api/graphs/"
        if path.startswith(prefix):
            graph_uuid, _, sub = path[len(prefix) :].partition("/")
            if not graph_uuid:
                return self._reject(404, "接口不存在")
            if not sub:
                if method == "GET":
                    return self._get_graph(graph_uuid)
                if method == "DELETE":
                    return self._delete_graph(graph_uuid)
                return self._reject(405, "不支持的请求方法")
            if sub == "run":
                if method != "POST":
                    return self._reject(405, "不支持的请求方法")
                return self._run_graph(graph_uuid)
            if sub == "init":
                if method != "POST":
                    return self._reject(405, "不支持的请求方法")
                return self._init_graph(graph_uuid)
            if sub == "runs":
                if method == "GET":
                    return self._list_runs(graph_uuid)
                if method == "DELETE":
                    return self._clear_runs(graph_uuid)
                return self._reject(405, "不支持的请求方法")
            if sub == "flow":
                if method != "GET":
                    return self._reject(405, "不支持的请求方法")
                return self._get_flow(graph_uuid)
            if sub.startswith("runs/") and len(sub) > len("runs/"):
                if method != "GET":
                    return self._reject(405, "不支持的请求方法")
                return self._get_run(graph_uuid, sub[len("runs/") :])
        self._reject(404, "接口不存在")

    # -- API -------------------------------------------------------------
    def _list_graphs(self):
        graphs = [
            {
                "uuid": item["uuid"],
                "name": item["name"],
                "created_at": item["created_at"],
                "status": item["status"],
            }
            for item in self.server.manager.list()
        ]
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
        except NotFound as exc:
            return self._reject(404, str(exc))
        self._json(
            200,
            {
                "uuid": meta["uuid"],
                "name": meta["name"],
                "created_at": meta["created_at"],
                "status": meta["status"],
                "error": meta.get("error"),
                "last_result": meta.get("last_result"),
            },
        )

    def _run_graph(self, graph_uuid):
        try:
            result = self.server.manager.run(graph_uuid)
        except NotFound as exc:
            return self._reject(404, str(exc))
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
        self._json(200, meta)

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
        """新到旧；文件缺失即空数组，坏文件跳过，不因为一条坏记录 500。"""
        if not self._require_graph(graph_uuid):
            return
        query = parse_qs(urlsplit(self.path).query)
        limit = _run_limit((query.get("limit") or [""])[0])
        if limit is None:
            return self._reject(400, "limit 必须是正整数")
        before = (query.get("before") or [""])[0]
        records = _read_runs(graph_uuid)
        records.sort(key=_started_at, reverse=True)
        if before:
            for index, record in enumerate(records):
                if record.get("run_id") == before:
                    records = records[index + 1 :]
                    break
        base_dir, workspace = _run_roots(self.server.manager, graph_uuid)
        summaries = [_run_summary(record) for record in records[:limit]]
        self._json(200, [_scrub_run(item, base_dir, workspace) for item in summaries])

    def _get_run(self, graph_uuid, run_id):
        if not self._require_graph(graph_uuid):
            return
        record = None
        directory = _runs_dir(graph_uuid)
        if directory is not None and _run_id_ok(run_id):
            record = _read_run_file(directory / f"{run_id}.json")
        if record is None:
            return self._reject(404, "没有这条运行记录")
        base_dir, workspace = _run_roots(self.server.manager, graph_uuid)
        self._json(200, _scrub_run(record, base_dir, workspace))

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
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", JSON_TYPE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass

    def _reject(self, status, message):
        self._json(status, {"ok": False, "error": message})


def _runs_dir(graph_uuid):
    """该图的运行记录目录 ``<RUNS_DIR>/<uuid>/<run_id>.json``；UUID 不合法返回 None。"""
    key = normalize_uuid(graph_uuid)
    return None if key is None else config.RUNS_DIR / key


def _run_id_ok(run_id):
    """run_id 直接拼文件名，先挡住分隔符、``..`` 与怪字符（路径穿越）。"""
    return (
        isinstance(run_id, str)
        and 0 < len(run_id) <= 200
        and run_id not in (".", "..")
        and _RUN_ID_OK.match(run_id) is not None
    )


def _read_run_file(path):
    """读一个 ``<run_id>.json``；不存在、不是 UTF-8 JSON 或不是对象时返回 None。"""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    try:
        record = json.loads(data.decode("utf-8-sig"))
    except ValueError:  # 含 UnicodeDecodeError
        return None
    return record if isinstance(record, dict) else None


def _read_runs(graph_uuid):
    """遍历该图的运行记录目录；目录不存在返回 []，单个坏文件跳过。"""
    directory = _runs_dir(graph_uuid)
    if directory is None:
        return []
    try:
        paths = sorted(directory.glob("*.json"))  # 按文件名先排，同 started_at 时顺序稳定
    except OSError:
        return []
    records = []
    for path in paths:
        record = _read_run_file(path)
        if record is not None:
            records.append(record)
    return records


def _run_roots(manager, graph_uuid):
    """读出口脱敏用的两个前缀：图目录与工作区（与 manager 出口兜底同源）。"""
    return manager.store.graph_dir(graph_uuid), manager.store.workspace_dir(graph_uuid)


def _scrub_run(value, base_dir, workspace_dir):
    """读出口脱敏：记录里每个字符串都过一遍 scrub，键名不动。

    落盘文件不脱敏（本机文件）；只有这里出去的报文不许带宿主机绝对路径。
    """
    if isinstance(value, str):
        return scrub(value, base_dir, workspace_dir)
    if isinstance(value, dict):
        return {
            key: _scrub_run(item, base_dir, workspace_dir)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_scrub_run(item, base_dir, workspace_dir) for item in value]
    return value


def _started_at(record):
    """按 started_at 排序的键；缺失或不是字符串时排到最后。"""
    value = record.get("started_at")
    return value if isinstance(value, str) else ""


def _run_summary(record):
    return {
        "run_id": record.get("run_id"),
        "status": record.get("status"),
        "started_at": record.get("started_at"),
        "duration_ms": record.get("duration_ms"),
        "label": record.get("label"),
    }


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
