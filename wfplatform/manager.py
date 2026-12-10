"""图的注册表与生命周期：UUID -> 常驻子进程、状态机、串行执行、删除与恢复。

状态机：pending -> initializing -> ready | error。
另有专门的运行状态（详情接口的 ``run`` 字段）：idle / running / ended / failed /
timeout，记录最近一次 run 的开始时间、用时与子进程用量。执行超时走单独的
``RunTimeout`` 类型，与运行期失败分成两个取值；超时照旧把 ``GRAPH.status``
置 error（节点报错仍是 200 + ok:false、图仍 ready）。
同一张图的 run 用一把锁串行排队（不同图各走各的子进程，互不影响）；
子进程超时、崩溃、协议异常都会把图置 error，不会静默继续。
每张图有独立工作区 ``<WORKSPACE_DIR>/<uuid>/``，作为引擎 ``${workspace}`` 注入。
每张图的运行记录在 ``<RUNS_DIR>/<uuid>/``（写者是 ``hooks/run_log``）；平台只负责
把它指给子进程、每轮跑完做保留清理、删图时整目录删掉，自己不写记录。
"""

import sys
import threading
import time
from datetime import datetime

from . import config, runs
from .store import Store, StoreError, normalize_uuid
from .worker import RunTimeout, Worker, WorkerError, scrub


class ManagerError(Exception):
    """平台业务错误基类。"""


class NotFound(ManagerError):
    """UUID 不存在。"""


class Rejected(ManagerError):
    """请求无法受理（超过图数量上限、图包不合法、平台已关闭）。"""


class GraphError(ManagerError):
    """图初始化或执行失败。"""


class GraphTimeout(GraphError):
    """单次执行超过 ``config.RUN_TIMEOUT``。

    从 :class:`wfplatform.worker.RunTimeout` 转出来，单独一个类型是为了让接口能
    给出机器可读的 ``code``（``run_timeout``），而不是让调用方去匹配 409 的文案：
    同一个 409 还承载「图未就绪」「图正在初始化」等别的情况。
    """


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
        # 最近一次运行（详情接口的 run 字段）：idle / running / ended / failed / timeout。
        # 刻意只在内存里：平台重启后一律回到 idle + 全 null（不从磁盘恢复「上次结果」，
        # 历史由 /runs 的运行记录提供）。
        self.run_state = "idle"
        self.run_started_at = None  # 带时区的 ISO 8601
        self.run_started = None  # time.perf_counter()，running 时用来算「到现在为止」
        self.run_elapsed_ms = None
        self.run_pid = None
        self.run_cpu_ms = None
        self.run_peak_rss_mb = None
        self.run_timeout_s = None  # 整数秒，只在 state=="timeout" 时非 None
        self.run_worker = None  # 正在跑的那个子进程句柄（采样按它取）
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

    def run_info(self):
        """详情接口的 ``run`` 字段（七个键）：状态、开始时间、用时、用量、超时上限。

        ``running`` 时 ``elapsed_ms`` 是「到现在为止」的用时（每次请求现算），资源读
        子进程采样线程的最近一次结果；取不到就是 ``None``，不造 0、不估算。
        ``timeout_s`` 只在 ``state=="timeout"`` 时是 ``config.RUN_TIMEOUT``（整数秒），
        其余状态一律 ``None``——超时上限这种机器可读的值不给前端去解析错误文案。
        """
        if self.run_state == "running":
            worker = self.run_worker
            sample = worker.resources() if worker is not None else {}
            return {
                "state": "running",
                "started_at": self.run_started_at,
                "elapsed_ms": _elapsed_ms(self.run_started),
                "pid": self.run_pid,
                "cpu_ms": sample.get("cpu_ms", self.run_cpu_ms),
                "peak_rss_mb": sample.get("peak_rss_mb", self.run_peak_rss_mb),
                "timeout_s": self.run_timeout_s,
            }
        return {
            "state": self.run_state,
            "started_at": self.run_started_at,
            "elapsed_ms": self.run_elapsed_ms,
            "pid": self.run_pid,
            "cpu_ms": self.run_cpu_ms,
            "peak_rss_mb": self.run_peak_rss_mb,
            "timeout_s": self.run_timeout_s,
        }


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

    def run_info(self, graph_uuid):
        """一张图的 ``run`` 字段；未知 UUID 抛 :class:`NotFound`（与详情接口同口径）。"""
        return self._find(graph_uuid).run_info()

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
            # 先开始采样再公开 running：接口不会看到「running 但资源还没采到」
            worker.begin_run()
            self._run_begin(graph, worker)
            try:
                result = worker.run()
            except RunTimeout as exc:
                # 执行超时：与运行期失败是两个状态，但图照现行为置 error
                self._run_settle(graph, worker, "timeout")
                self._run_failed(graph, worker, str(exc))
                raise GraphTimeout(str(exc)) from exc
            except WorkerError as exc:
                self._run_settle(graph, worker, "failed")
                self._run_failed(graph, worker, str(exc))
                raise GraphError(str(exc)) from exc
            except BaseException:
                # 协议/内部异常也不能把 run 状态挂在 running 上
                self._run_settle(graph, worker, "failed")
                raise
            else:
                # 节点报错是 200 + ok:false（图仍 ready），但这一轮算 failed
                self._run_settle(
                    graph, worker, "ended" if result.get("ok") else "failed"
                )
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
                # 「正在初始化」只认真的有在途初始化：重启后 restored 图的初始
                # status 也是 pending，但此时没有 worker、也没有 init 线程
                # （worker is None、init_started 为假），不能当成「正在初始化」——
                # 否则重启后 pending 图永远 409。
                # ready 图不算：初始化已结束（init_started 只是停在 True 上），
                # 重起初始化正是这个接口的常规用法。
                in_flight = graph.status == "initializing" or (
                    graph.status != "ready"
                    and graph.worker is not None
                    and graph.init_started
                )
                if in_flight:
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
        """删图：等这张图的 run 结束，再摘子进程、删目录与记录。

        锁顺序与 :meth:`run` 完全一致——先 ``graph.lock``（同图 run 串行的那把），
        再 ``self._lock``（全局表）。反过来先拿 ``self._lock`` 再去等 ``graph.lock``
        会和 run 互等：run 在 ``graph.lock`` 里还要再拿一次 ``self._lock``。

        要等一整个进行中的 run 是预期行为，最长 ``config.RUN_TIMEOUT``：delete 等的
        是「目录和工作区不再被使用」，否则 Windows 上 rmtree 会和正在跑的子进程抢
        文件（或者删完又被写回来）。等锁期间图仍在表里，新到的 run 会排队；等
        ``removed`` 置上之后，排队的 run 拿到的是 NotFound。
        """
        graph = self._find(graph_uuid)
        with graph.lock:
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

    # -- 运行状态与用量 --------------------------------------------------
    def _run_begin(self, graph, worker):
        """一轮开始：记开始时刻与子进程 pid；资源从 None 起（采样线程会填）。"""
        with self._lock:
            if graph.removed:
                return
            graph.run_state = "running"
            graph.run_started_at = _now_iso()
            graph.run_started = time.perf_counter()
            graph.run_elapsed_ms = None
            graph.run_pid = worker.pid
            graph.run_cpu_ms = None
            graph.run_peak_rss_mb = None
            graph.run_timeout_s = None
            graph.run_worker = worker

    def _run_settle(self, graph, worker, state):
        """一轮结束：记总用时与最后一组用量；``state`` 是 ended / failed / timeout。"""
        elapsed = _elapsed_ms(graph.run_started)
        sample = worker.resources()
        with self._lock:
            if graph.removed:
                return
            graph.run_state = state
            graph.run_elapsed_ms = elapsed
            graph.run_worker = None
            # 超时上限只在超时那一支给（整数秒），其余状态一律 None
            graph.run_timeout_s = (
                int(config.RUN_TIMEOUT) if state == "timeout" else None
            )
            if sample.get("cpu_ms") is not None:
                graph.run_cpu_ms = sample["cpu_ms"]
            if sample.get("peak_rss_mb") is not None:
                graph.run_peak_rss_mb = sample["peak_rss_mb"]
            if graph.run_pid is None:
                graph.run_pid = worker.pid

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
        """执行失败：置 error、记一份失败摘要；图被 delete/close 接管时什么都不改。

        这里不看 ``graph.worker`` 还是不是它：子进程被父进程 kill 掉时，读线程会
        先一步把图置成「意外退出」，超时的文案必须盖回「执行超时（N 秒）」。
        """
        with self._lock:
            if graph.removed:
                return
            if graph.worker is worker:
                graph.worker = None
            graph.status = "error"
            graph.error = message
            # 这一轮没有结构化结果（超时 / 子进程异常），摘要按失败记
            graph.last_result = {
                "ok": False,
                "run_id": None,
                "duration_ms": None,
            }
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


def _now_iso():
    """带时区的 ISO 8601（本机时区，毫秒精度）；未跑过时接口给的是 null。"""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _elapsed_ms(started):
    """从 :func:`time.perf_counter` 起点到现在的毫秒数；没起点返回 ``None``。

    用 ``perf_counter`` 而不是 ``monotonic``：Windows 上 Python 3.12 的
    ``monotonic`` 只有 ~15.6 毫秒粒度，比这短的一轮会被算成 0。四舍五入到整毫秒，
    亚毫秒的一轮读作 0 也是对的（不补非零初值，也不从别处估一个来「看起来有值」）。
    """
    if started is None:
        return None
    return int(round((time.perf_counter() - started) * 1000))


def _log(message):
    """平台日志一行；不写文件，stderr 就是日志。"""
    print(f"[运行平台] {message}", file=sys.stderr, flush=True)
