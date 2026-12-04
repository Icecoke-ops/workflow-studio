"""图的注册表与生命周期：UUID -> 常驻子进程、状态机、串行执行、删除与恢复。

状态机：pending -> initializing -> ready | error。
同一张图的 run 用一把锁串行排队（不同图各走各的子进程，互不影响）；
子进程超时、崩溃、协议异常都会把图置 error，不会静默继续。
每张图有独立工作区 ``<WORKSPACE_DIR>/<uuid>/``，作为引擎 ``${workspace}`` 注入。
每张图的运行记录在 ``<RUNS_DIR>/<uuid>/``（写者是 ``hooks/run_log``）；平台只负责
把它指给子进程、每轮跑完做保留清理、删图时整目录删掉，自己不写记录。
"""

import sys
import threading

from . import config, runs
from .store import Store, StoreError, normalize_uuid
from .worker import Worker, WorkerError, scrub


class ManagerError(Exception):
    """平台业务错误基类。"""


class NotFound(ManagerError):
    """UUID 不存在。"""


class Rejected(ManagerError):
    """请求无法受理（超过图数量上限、图包不合法、平台已关闭）。"""


class GraphError(ManagerError):
    """图初始化或执行失败。"""


class _Graph:
    """一张图在内存里的全部状态；meta.json 里的 status 只是初始值。"""

    def __init__(self, meta):
        self.uuid = meta["uuid"]
        self.name = meta.get("name") or ""
        self.created_at = meta.get("created_at") or ""
        self.status = "pending"
        self.error = None
        self.worker = None
        self.last_result = None
        self.lock = threading.Lock()  # 同图 run 串行
        self.init_event = threading.Event()
        self.init_started = False
        self.removed = False

    def meta(self):
        data = {
            "uuid": self.uuid,
            "name": self.name,
            "created_at": self.created_at,
            "status": self.status,
        }
        if self.error:
            data["error"] = self.error
        if self.last_result is not None:
            data["last_result"] = dict(self.last_result)
        return data


class Manager:
    def __init__(self, store=None):
        self.store = store if store is not None else Store()
        self._graphs = {}
        self._lock = threading.Lock()
        self._closed = False

    # -- 清单与恢复 ------------------------------------------------------
    def recover(self):
        """清理半成品、恢复清单、补齐工作区；重启后一律回到 pending。"""
        self.store.cleanup()
        for meta in self.store.all():
            self.store.ensure_workspace(meta["uuid"])
            with self._lock:
                if self._closed:
                    break
                if meta["uuid"] not in self._graphs:
                    self._graphs[meta["uuid"]] = _Graph(meta)
        self._sweep_runs()
        return self.list()

    def list(self):
        with self._lock:
            graphs = list(self._graphs.values())
        return [graph.meta() for graph in graphs]

    def get(self, graph_uuid):
        return self._find(graph_uuid).meta()

    # -- 提交 / 执行 / 删除 ----------------------------------------------
    def submit(self, zip_path, name=""):
        # 解包慢，放在锁外；锁内只做计数检查、写完成标记、入表。
        try:
            graph_uuid, flow = self.store.stage(zip_path)
        except StoreError as exc:
            raise Rejected(str(exc)) from exc
        try:
            with self._lock:
                self._check_open()
                if len(self._graphs) >= config.MAX_GRAPHS:
                    raise Rejected(f"图数量已达上限（{config.MAX_GRAPHS}）")
                meta = self.store.finalize(graph_uuid, flow, name)
                graph = _Graph(meta)
                self._graphs[graph.uuid] = graph
        except BaseException:
            self.store.discard(graph_uuid)
            raise
        self._start_init(graph)
        return graph.meta()

    def run(self, graph_uuid):
        graph = self._find(graph_uuid)
        self._ensure_ready(graph)
        with graph.lock:
            with self._lock:
                if graph.removed:
                    raise NotFound("图不存在")
                worker = graph.worker
                error = graph.error
                status = graph.status
            if status != "ready" or worker is None:
                raise GraphError(error or "图未就绪")
            try:
                result = worker.run()
            except WorkerError as exc:
                self._run_failed(graph, worker, str(exc))
                raise GraphError(str(exc)) from exc
            finally:
                # 清理必须在同图锁内：锁一放，下一轮就可能开始往同一目录写。
                self._trim_runs(graph.uuid)
        flow = result.get("flow") or {}
        summary = {
            "ok": bool(result.get("ok")),
            "run_id": flow.get("run_id"),
            "duration_ms": flow.get("duration_ms"),
        }
        with self._lock:
            if not graph.removed:
                graph.last_result = summary
        self._redact(graph, result)
        return result

    def reinit(self, graph_uuid):
        """停掉旧子进程、清 error 并重新初始化；UUID 与图定义不变。"""
        graph = self._find(graph_uuid)
        with graph.lock:
            with self._lock:
                if graph.removed:
                    raise NotFound("图不存在")
                if graph.status in ("pending", "initializing"):
                    raise GraphError("图正在初始化")
                worker, graph.worker = graph.worker, None
                graph.status = "pending"
                graph.error = None
                graph.init_event.clear()
                graph.init_started = False
            if worker is not None:
                worker.stop()
        self._start_init(graph)
        if not graph.init_event.wait(config.INIT_TIMEOUT * 2):
            raise GraphError(f"图初始化超时（{config.INIT_TIMEOUT} 秒）")
        return self.get(graph.uuid)

    def delete(self, graph_uuid):
        graph = self._find(graph_uuid)
        with self._lock:
            if graph.removed:
                raise NotFound("图不存在")
            graph.removed = True
            # 无条件先摘掉子进程：初始化中 worker 可能刚启动但还没到 ready。
            worker = graph.worker
            graph.worker = None
            graph.init_event.set()
        if worker is not None:
            worker.stop()
        try:
            self.store.delete(graph.uuid)
        except StoreError as exc:
            with self._lock:
                graph.removed = False
                graph.status = "error"
                graph.error = str(exc)
            raise GraphError(str(exc)) from exc
        self._drop_runs(graph.uuid)
        with self._lock:
            self._graphs.pop(graph.uuid, None)
        return graph.meta()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            workers = []
            for graph in self._graphs.values():
                graph.removed = True
                graph.init_event.set()
                worker, graph.worker = graph.worker, None
                workers.append(worker)
            self._graphs.clear()
        for worker in workers:
            if worker is not None:
                worker.stop()

    # -- 内部 ------------------------------------------------------------
    def _check_open(self):
        if self._closed:
            raise Rejected("平台已关闭")

    def _find(self, graph_uuid):
        key = normalize_uuid(graph_uuid)
        with self._lock:
            graph = None if key is None else self._graphs.get(key)
        if graph is None or graph.removed:
            raise NotFound("图不存在")
        return graph

    def _start_init(self, graph):
        with self._lock:
            if graph.removed or self._closed or graph.init_started:
                return
            graph.init_started = True
            graph.status = "initializing"
        threading.Thread(target=self._initialize, args=(graph,), daemon=True).start()

    def _initialize(self, graph):
        runs_dir = runs.dir_for(graph.uuid)
        worker = Worker(
            self.store.graph_dir(graph.uuid),
            self.store.workspace_dir(graph.uuid),
            runs_dir=runs_dir,
            label=graph.name,
        )
        if worker.run_log_enabled:
            # 目录不存在先建；建不出来只打日志（钩子 install 会自己报错退出）。
            self._make_runs_dir(runs_dir)
        worker.on_exit = lambda: self._worker_exited(graph, worker)
        # 登记和拉起必须在同一把锁里：delete 拿到锁时，要么还没 spawn（之后不会再 spawn），
        # 要么子进程已经在手（能 stop 掉）。spawn 只做 Popen，不等待 ready。
        try:
            with self._lock:
                if graph.removed or self._closed:
                    graph.init_event.set()
                    return
                graph.worker = worker
                worker.spawn()
            worker.wait_ready()
            worker.init()
        except WorkerError as exc:
            self._discard_worker(graph, worker)
            worker.stop()
            self._fail(graph, str(exc))
            return
        except BaseException as exc:  # 初始化线程不能静默死掉、图不能永久 initializing
            self._discard_worker(graph, worker)
            worker.stop()
            self._fail(graph, f"初始化异常：{type(exc).__name__}")
            return
        with self._lock:
            removed = graph.removed or self._closed
            ours = graph.worker is worker
            if ours:
                if removed or not worker.alive:
                    graph.worker = None
                    if not removed:
                        graph.status = "error"
                        graph.error = "执行子进程意外退出"
                else:
                    graph.status = "ready"
                    graph.error = None
            alive = worker.alive
            graph.init_event.set()
        if removed or not alive:
            worker.stop()

    def _ensure_ready(self, graph):
        with self._lock:
            removed = graph.removed
            status = graph.status
            error = graph.error
        if removed:
            raise NotFound("图不存在")
        if status == "ready":
            return
        if status == "error":
            raise GraphError(error or "图处于错误状态")
        self._start_init(graph)
        if not graph.init_event.wait(config.INIT_TIMEOUT * 2):
            raise GraphError(f"图初始化超时（{config.INIT_TIMEOUT} 秒）")
        with self._lock:
            removed = graph.removed
            status = graph.status
            error = graph.error
        if removed:
            raise NotFound("图不存在")
        if status != "ready":
            raise GraphError(error or "图初始化失败")

    def _redact(self, graph, payload):
        """出口兜底：即使子进程侧漏了，也按图目录与工作区再抹一遍路径。"""
        base_dir = self.store.graph_dir(graph.uuid)
        workspace = self.store.workspace_dir(graph.uuid)
        errors = payload.get("errors")
        if isinstance(errors, list):
            payload["errors"] = [scrub(item, base_dir, workspace) for item in errors]
        for node in payload.get("nodes") or []:
            if node.get("error"):
                node["error"] = scrub(node["error"], base_dir, workspace)

    def _run_failed(self, graph, worker, message):
        """执行失败：只有图还在、worker 还是它时才收尾，被 delete/close 接管的交给对方。"""
        with self._lock:
            ours = not graph.removed and graph.worker is worker
            if ours:
                graph.worker = None
                graph.status = "error"
                graph.error = message
        if ours:
            worker.stop()

    def _discard_worker(self, graph, worker):
        with self._lock:
            if graph.worker is worker:
                graph.worker = None

    def _fail(self, graph, message):
        with self._lock:
            if self._closed or graph.removed:
                return
            graph.status = "error"
            graph.error = message
            graph.worker = None
        graph.init_event.set()

    def _worker_exited(self, graph, worker):
        """子进程在没人主动停止时死掉：立即置 error，别的图不受影响。"""
        with self._lock:
            if self._closed or graph.removed or graph.worker is not worker:
                return
            graph.worker = None
            graph.status = "error"
            graph.error = "执行子进程意外退出"
        graph.init_event.set()

    # -- 运行记录（写者是钩子，这里只管目录与保留清理） ------------------
    def _make_runs_dir(self, runs_dir):
        """确保记录目录存在；失败只打日志，真正的错由钩子 install 报。"""
        try:
            runs_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            _log(f"无法创建运行记录目录（{_reason(exc)}）")

    def _trim_runs(self, graph_uuid):
        """保留清理：超过保留天数或条数超限的旧记录删掉。

        调用方必须在 ``graph.lock`` 内、``worker.run()`` 返回之后调。清理是事后
        数据的事，任何失败（磁盘满、权限、意外值）都只打一行日志，绝不让一次
        已经跑完的 run 因此变成失败。
        """
        try:
            runs.trim(runs.dir_for(graph_uuid))
        except Exception as exc:  # 清理不影响运行结果，最宽口径吞掉并留日志
            _log(f"运行记录清理失败（{_reason(exc)}）")

    def _drop_runs(self, graph_uuid):
        """删图时连带删记录目录；删不掉只打日志（图已经删了，不能因此报错）。"""
        try:
            runs.drop(runs.dir_for(graph_uuid))
        except OSError as exc:
            _log(f"运行记录删除失败（{_reason(exc)}）")

    def _sweep_runs(self):
        """启动时删掉已经没有对应图的记录目录（配合 ``store.cleanup()``）。"""
        known = {meta["uuid"] for meta in self.store.all()}
        try:
            entries = list(config.RUNS_DIR.iterdir())
        except FileNotFoundError:
            return
        except OSError as exc:
            _log(f"运行记录扫描失败（{_reason(exc)}）")
            return
        for entry in entries:
            if entry.name in known or not entry.is_dir():
                continue
            if normalize_uuid(entry.name) is None:
                continue
            self._drop_runs(entry.name)


def _reason(exc):
    """日志里的短原因：只取系统错误文案，不带路径。"""
    return getattr(exc, "strerror", None) or type(exc).__name__


def _log(message):
    """平台日志一行；不写文件，stderr 就是日志。"""
    print(f"[运行平台] {message}", file=sys.stderr, flush=True)
