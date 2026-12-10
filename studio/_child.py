"""子进程公共设施：Windows Job Object、终止、stderr 尾巴、端口文件读取、CPU/内存用量。

调试会话（长生命周期）和 runner（一次 run 一个子进程）各自管自己的生命周期，
这里只提供零件；除了每个子进程自己的 stderr 读线程，没有全局会话或后台线程。
"""

import ctypes
import os
import subprocess
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMP_DIR = Path(tempfile.gettempdir()) / "workflow-studio"
LOG_LINES = 200
TAIL_LINES = 20
STOP_TIMEOUT = 3.0

_JOB_KILL_ON_JOB_CLOSE = 0x2000
_JOB_EXTENDED_LIMIT = 9
_PROCESS_QUERY = 0x0400 | 0x0010  # QUERY_INFORMATION | VM_READ
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def spawn(command, cwd):
    """起不占窗口、stdout 丢弃、stderr 交给 StderrTail 收的子进程。"""
    env = dict(os.environ)
    # cwd 是项目根，仓库根经 PYTHONPATH 传进去，否则 -m iceengine 找不到
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT), env.get("PYTHONPATH", "")) if part
    )
    return subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=NO_WINDOW,
    )


class StderrTail:
    """后台把 stderr 读成最多 LOG_LINES 行；必须在 spawn 之后立刻创建。

    不读会把管道写满，子进程卡在写 stderr 上。
    """

    def __init__(self, stream):
        self._lines = deque(maxlen=LOG_LINES)
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        self._thread.start()

    def _pump(self, stream):
        try:
            for raw in stream:
                with self._lock:
                    self._lines.append(raw.decode("utf-8", "replace").rstrip("\r\n"))
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def tail(self, count):
        with self._lock:
            return list(self._lines)[-count:]

    def close(self, timeout=2.0):
        self._thread.join(timeout=timeout)


def terminate(process, timeout=STOP_TIMEOUT):
    """先 terminate 等 ``timeout`` 秒，仍不退就 kill；已退出则什么都不做。"""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def read_port_file(path):
    """读子进程写出的端口文件，返回 ``(端口, 原文)``；不是合法端口时端口为 None。"""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None, ""
    # 先去前导零再判长度：int() 对超长数字串会抛 ValueError
    stripped = text.lstrip("0") or "0"
    if len(stripped) <= 5 and stripped.isdigit() and 1 <= int(stripped) <= 65535:
        return int(stripped), text
    return None, text


def attach_job(process):
    """建「句柄关闭即终止成员」的 Job Object 并装入子进程。

    返回 ``(job, error)``；失败时 job 为 None、error 是 Win32 错误码。
    非 Windows 返回 ``(None, None)``（没有 job 可建，不算失败）。
    """
    job, error = create_job()
    if job is None:
        return None, error
    assigned, error = assign_job(job, process.pid)
    if assigned:
        return job, None
    close_job(job)
    return None, error


def warn_job_failed(name, error):
    """Job Object 不可用的降级提示；调用方自己保证只警告一次。"""
    print(
        f"[警告] 无法把{name}子进程加入 Windows Job Object"
        f"（GetLastError={error}），Studio 被强杀时子进程可能残留",
        file=sys.stderr,
    )


# ---- Windows Job Object：父进程死掉时连带子进程 ---------------------------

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
        ("IoInfo", ctypes.c_uint64 * 6),  # 6 个计数器只占布局，不读
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _MemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_WINAPI = None
_PSAPI = None


def _winapi():
    """取 kernel32 并固定签名；不设 restype 的话 64 位句柄会被截断。"""
    global _WINAPI
    if _WINAPI is None:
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
        api.GetProcessTimes.argtypes = (
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        api.GetProcessTimes.restype = ctypes.c_int
        _WINAPI = api
    return _WINAPI


def _psapi():
    global _PSAPI
    if _PSAPI is None:
        api = ctypes.WinDLL("psapi", use_last_error=True)
        api.GetProcessMemoryInfo.argtypes = (
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        )
        api.GetProcessMemoryInfo.restype = ctypes.c_int
        _PSAPI = api
    return _PSAPI


def create_job():
    """建一个“句柄关闭即终止成员”的 Job Object；返回 (句柄, GetLastError)。"""
    if os.name != "nt":
        return None, None
    api = _winapi()
    handle = api.CreateJobObjectW(None, None)
    if not handle:
        return None, ctypes.get_last_error()
    limits = _ExtendedLimit()
    limits.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_JOB_CLOSE
    ok = api.SetInformationJobObject(
        handle, _JOB_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits)
    )
    if not ok:
        error = ctypes.get_last_error()
        api.CloseHandle(handle)
        return None, error
    return handle, None


def assign_job(job, pid):
    """把进程放进 job；返回 (是否成功, GetLastError)。"""
    api = _winapi()
    process = api.OpenProcess(0x0100 | 0x0001, 0, pid)  # SET_QUOTA | TERMINATE
    if not process:
        return False, ctypes.get_last_error()
    try:
        if api.AssignProcessToJobObject(job, process):
            return True, None
        return False, ctypes.get_last_error()
    finally:
        api.CloseHandle(process)


def close_job(job):
    if job:
        _winapi().CloseHandle(job)


# ---- 进程用量：退出后按句柄查 CPU / 峰值内存 ------------------------------

def open_query(pid):
    """打开一个能查用量的进程句柄，拿不到返回 None。

    要在子进程还活着时打开并留到退出后再查：进程退出后 PID 可能被复用，
    再按 pid 打开会拿到别人的。
    """
    if os.name != "nt":
        return None
    return _winapi().OpenProcess(_PROCESS_QUERY, 0, pid) or None


def close_handle(handle):
    if handle:
        _winapi().CloseHandle(handle)


def process_usage(handle):
    """``{"cpu_ms": int, "peak_rss_mb": float}``；查询失败返回 None。"""
    if not handle:
        return None
    api = _winapi()
    created = ctypes.c_uint64()
    exited = ctypes.c_uint64()
    kernel = ctypes.c_uint64()
    user = ctypes.c_uint64()
    if not api.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    ):
        return None
    counters = _MemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    if not _psapi().GetProcessMemoryInfo(
        handle, ctypes.byref(counters), counters.cb
    ):
        return None
    return {
        "cpu_ms": (kernel.value + user.value) // 10000,  # FILETIME 是 100ns
        "peak_rss_mb": round(counters.PeakWorkingSetSize / (1024 * 1024), 1),
    }
