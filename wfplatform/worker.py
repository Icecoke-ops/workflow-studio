"""单图执行子进程，以及父侧的进程句柄。

子进程以图目录为工作目录，只走 stdin/stdout JSON 行协议，不监听端口：

    命令  {"cmd":"init"} / {"cmd":"run","id":N} / {"cmd":"stop"}
    事件  {"event":"ready"} / {"event":"inited","ok":...}
          {"event":"result","id":N,"result":...} / {"event":"error",...}

stdout 专用于协议：启动后把 ``sys.stdout`` 指向 stderr，插件自己的 print
不会污染协议。父侧对超时、进程死亡、协议垃圾一律显式报错。
"""

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path

from engine import runner, serialize
from engine.errors import ValidationFailed
from engine.registry import Registry

from . import config

_PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 兜底：错误文案里的宿主机路径统一抹掉。
# 覆盖盘符路径（允许空格，如 C:\Program Files）、UNC、正斜杠 UNC、~ 路径。
_ABS_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\|(?<!:)//|~[\\/])"
    r"(?:[^\\/:*?\"<>|\r\n]+[\\/])*"
    r"[^\s\\/:*?\"<>|，。；：）]+"
    r"(?=[\s'\"<>|，。；：）]|$)"
)
# OSError 的 str() 会把路径里的每个反斜杠写成两个；这类「双写」路径单独兜底。
_ABS_PATH_ESCAPED = re.compile(
    r"(?:[A-Za-z]:\\\\|\\\\\\\\|~\\\\|(?<!:)//)[^'\"\r\n，。；：）]*"
)


class WorkerError(Exception):
    """子进程启动、协议、超时或退出异常。"""


class _InitError(Exception):
    """init 阶段失败，文案已经可以回给调用方。"""


def _reason(exc):
    return getattr(exc, "strerror", None) or "系统错误"


# ---- Windows Job Object：平台被强杀时连带子进程 --------------------------
# 只给 worker 自己用；studio/_child.py 有同款实现，但平台不 import studio。

_JOB_KILL_ON_JOB_CLOSE = 0x2000
_JOB_EXTENDED_LIMIT = 9


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_void_p),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", ctypes.c_uint64 * 6),  # 只占布局，不读
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    api.CreateJobObjectW.restype = ctypes.c_void_p
    api.SetInformationJobObject.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    )
    api.SetInformationJobObject.restype = ctypes.c_int
    api.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    api.AssignProcessToJobObject.restype = ctypes.c_int
    api.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    api.OpenProcess.restype = ctypes.c_void_p
    api.CloseHandle.argtypes = (ctypes.c_void_p,)
    api.CloseHandle.restype = ctypes.c_int
    return api


def _attach_job(process):
    """把子进程放进「最后一个句柄关闭就终止成员」的 Job Object。

    平台被强杀时 OS 关闭句柄，卡在死循环里的插件进程也活不下来。
    非 Windows、或系统调用失败时返回 None（降级，不影响正常执行）。
    """
    if os.name != "nt":
        return None
    try:
        api = _kernel32()
        job = api.CreateJobObjectW(None, None)
        if not job:
            return None
        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_JOB_CLOSE
        if not api.SetInformationJobObject(
            job, _JOB_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            api.CloseHandle(job)
            return None
        handle = api.OpenProcess(0x0100 | 0x0001, 0, process.pid)  # SET_QUOTA | TERMINATE
        if not handle:
            api.CloseHandle(job)
            return None
        try:
            if not api.AssignProcessToJobObject(job, handle):
                api.CloseHandle(job)
                return None
        finally:
            api.CloseHandle(handle)
        return job
    except OSError:
        return None


def _close_job(job):
    if job is not None:
        try:
            _kernel32().CloseHandle(job)
        except OSError:
            pass


def scrub(text, base_dir, workspace_dir=None):
    """错误文案里不留宿主机绝对路径：已知目录变相对路径，其余路径变占位符。

    ``str(OSError)`` 会把路径里的每个反斜杠写成两个（``'C:\\\\Users\\\\…'``），
    所以已知目录前缀和盘符路径都要同时处理单反斜杠与双写两种写法。
    """
    text = str(text)
    for root in (workspace_dir, base_dir, _PROJECT_ROOT):
        if not root:
            continue
        plain = str(root)
        escaped = plain.replace(os.sep, os.sep * 2)
        text = text.replace(escaped + os.sep * 2, "").replace(escaped, "")
        text = text.replace(plain + os.sep, "").replace(plain, "")
    text = _ABS_PATH_ESCAPED.sub("<路径>", text)
    return _ABS_PATH.sub("<路径>", text)


# ---- 子进程 ------------------------------------------------------------

def _send(stream, payload):
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stream.flush()


def _read_flow(base_dir):
    try:
        text = (base_dir / "flow.json").read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise _InitError(f"读取 flow.json 失败：{_reason(exc)}") from exc
    try:
        return json.loads(text)
    except ValueError as exc:
        raise _InitError(f"flow.json 不是合法 JSON：{exc}") from exc


def _load(base_dir, workspace):
    """只加载包内 plugins/，建好全部节点实例并常驻；工作区注入 ${workspace}。"""
    raw = _read_flow(base_dir)
    plugins_dir = base_dir / "plugins"
    cli_env = {"workspace": str(workspace)} if workspace is not None else None
    try:
        registry = (
            Registry().load(plugins_dir) if plugins_dir.is_dir() else Registry().load()
        )
        return runner.prepare(registry, raw, cli_env=cli_env)
    except ValidationFailed as exc:
        raise _InitError(
            "工作流校验未通过：" + "；".join(exc.report.errors)
        ) from exc
    except Exception as exc:  # 插件加载、建实例失败等，都作为初始化失败回给父进程
        raise _InitError(str(exc) or type(exc).__name__) from exc


def _run(protocol, execution, run_id, base_dir, workspace):
    error = None
    try:
        runner.run_once(execution)
    except Exception as exc:  # 执行期失败也回结构化结果，不是协议错误
        error = exc
    try:
        payload = serialize.serialize(
            execution,
            error,
            max_rows=config.RESULT_MAX_ROWS,
            max_bytes=config.RESULT_MAX_BYTES,
        )
    except Exception as exc:
        _send(
            protocol,
            {
                "event": "error",
                "id": run_id,
                "error": scrub(f"结果序列化失败：{exc}", base_dir, workspace),
            },
        )
        return
    payload["errors"] = [
        scrub(item, base_dir, workspace) for item in payload.get("errors", [])
    ]
    for node in payload.get("nodes", []):
        if node.get("error"):
            node["error"] = scrub(node["error"], base_dir, workspace)
    _send(protocol, {"event": "result", "id": run_id, "result": payload})


def main():
    protocol = sys.stdout
    sys.stdout = sys.stderr
    base_dir = Path.cwd()
    workspace = None
    _send(protocol, {"event": "ready"})
    execution = None
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                command = json.loads(line)
            except ValueError:
                _send(protocol, {"event": "error", "error": "命令不是合法 JSON"})
                continue
            if not isinstance(command, dict):
                _send(protocol, {"event": "error", "error": "命令必须是 JSON 对象"})
                continue
            cmd = command.get("cmd")
            if cmd == "init":
                if execution is not None:
                    execution.close()
                    execution = None
                raw_workspace = command.get("workspace")
                if raw_workspace is not None and not isinstance(raw_workspace, str):
                    _send(
                        protocol,
                        {
                            "event": "inited",
                            "ok": False,
                            "error": "init 命令的 workspace 必须是字符串",
                        },
                    )
                    continue
                workspace = Path(raw_workspace) if raw_workspace else None
                try:
                    execution = _load(base_dir, workspace)
                except _InitError as exc:
                    _send(
                        protocol,
                        {
                            "event": "inited",
                            "ok": False,
                            "error": scrub(exc, base_dir, workspace),
                        },
                    )
                else:
                    _send(protocol, {"event": "inited", "ok": True})
            elif cmd == "run":
                run_id = command.get("id")
                if execution is None:
                    _send(
                        protocol,
                        {"event": "error", "id": run_id, "error": "图尚未初始化"},
                    )
                else:
                    _run(protocol, execution, run_id, base_dir, workspace)
            elif cmd == "stop":
                break
            else:
                _send(protocol, {"event": "error", "error": "未知命令"})
    finally:
        if execution is not None:
            execution.close()
    return 0


# ---- 父侧句柄 ----------------------------------------------------------

def _pump(worker):
    try:
        for line in worker._process.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if isinstance(event, dict):
                worker._events.put(event)
            else:
                worker._events.put({"event": "__garbage__"})
    except Exception:
        pass
    finally:
        worker._events.put(None)
        callback = worker.on_exit
        if callback is not None and not worker._stopping:
            try:
                callback()
            except Exception:
                pass


def _drain(stream):
    """stderr 必须有人读，否则子进程写满管道会卡死；内容不进任何返回。"""
    try:
        for _ in stream:
            pass
    except Exception:
        pass


class Worker:
    """一张图对应的子进程句柄。"""

    def __init__(self, graph_dir, workspace=None):
        self.graph_dir = Path(graph_dir)
        self.workspace = None if workspace is None else Path(workspace)
        self.on_exit = None  # 非主动停止时由读线程回调，通知 manager 置 error
        self._process = None
        self._events = queue.Queue()
        self._stopping = False
        self._next_id = 0
        self._job = None
        self._stop_lock = threading.Lock()

    @property
    def alive(self):
        """子进程是否还在运行（初始化成功与意外退出都靠它判定）。"""
        return self._process is not None and self._process.poll() is None

    def spawn(self):
        """只拉起子进程；manager 在锁内调用它，必须快，不等待 ready。"""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_PROJECT_ROOT) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            self._process = subprocess.Popen(
                [sys.executable, "-u", "-m", "wfplatform.worker"],
                cwd=str(self.graph_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
        except OSError as exc:
            raise WorkerError(f"无法启动执行子进程：{_reason(exc)}") from exc
        self._job = _attach_job(self._process)
        threading.Thread(target=_pump, args=(self,), daemon=True).start()
        threading.Thread(
            target=_drain, args=(self._process.stderr,), daemon=True
        ).start()

    def wait_ready(self):
        if self._wait(config.INIT_TIMEOUT, "子进程启动").get("event") != "ready":
            self.stop()
            raise WorkerError("执行子进程未按协议就绪")

    def init(self):
        payload = {"cmd": "init"}
        if self.workspace is not None:
            payload["workspace"] = str(self.workspace)
        self._send(payload)
        event = self._wait(config.INIT_TIMEOUT, "初始化")
        if event.get("event") != "inited":
            self._kill()
            raise WorkerError("执行子进程协议异常：期望 inited 事件")
        if not event.get("ok"):
            raise WorkerError(event.get("error") or "图初始化失败")

    def run(self):
        self._next_id += 1
        run_id = self._next_id
        self._send({"cmd": "run", "id": run_id})
        event = self._wait(config.RUN_TIMEOUT, "执行")
        kind = event.get("event")
        if kind == "result":
            result = event.get("result")
            if event.get("id") != run_id or not isinstance(result, dict):
                self._kill()
                raise WorkerError("执行子进程返回的结果与请求不匹配")
            return result
        if kind == "error":
            if event.get("id") != run_id:
                self._kill()
                raise WorkerError("执行子进程返回的错误与请求不匹配")
            raise WorkerError(event.get("error") or "执行失败")
        self._kill()
        raise WorkerError("执行子进程协议异常：期望 result 事件")

    def stop(self):
        # delete 与初始化线程可能同时停同一个子进程；串行化避免并发写管道。
        with self._stop_lock:
            self._stopping = True
            process = self._process
            if process is None:
                self._close_job()
                return
            if process.poll() is None:
                try:
                    self._send({"cmd": "stop"})
                except WorkerError:
                    pass
                try:
                    process.wait(timeout=config.WORKER_STOP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    self._kill()
            # 管道不在这里关：读线程可能还在读，关闭会与它抢句柄；
            # 子进程退出后管道已 EOF，随 Popen 对象回收即可。
            self._close_job()

    def _close_job(self):
        job, self._job = self._job, None
        _close_job(job)

    # -- 内部 ------------------------------------------------------------
    def _send(self, payload):
        process = self._process
        if process is None or process.stdin is None:
            raise WorkerError("执行子进程未运行")
        try:
            process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise WorkerError(f"向执行子进程发送命令失败：{_reason(exc)}") from exc

    def _wait(self, timeout, what):
        try:
            event = self._events.get(timeout=timeout)
        except queue.Empty:
            self._kill()
            raise WorkerError(f"{what}超时（{timeout:g} 秒）") from None
        if event is None:
            code = self._process.poll() if self._process is not None else None
            detail = "无退出码" if code is None else f"退出码 {code}"
            raise WorkerError(f"执行子进程意外退出（{detail}）")
        if event.get("event") == "__garbage__":
            self._kill()
            raise WorkerError("执行子进程输出了无法解析的协议数据")
        return event

    def _kill(self):
        process = self._process
        if process is None or process.poll() is not None:
            return
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=config.WORKER_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            pass


if __name__ == "__main__":
    sys.exit(main())
