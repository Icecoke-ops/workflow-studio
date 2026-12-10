"""调试会话：把一次运行交给 ``python -m iceengine run --hook hooks/http_debug`` 子进程。

Studio 只负责起进程、收 stderr 尾巴、停止和清理；执行与 WebSocket 全在钩子里。
就绪信号是钩子写出的端口文件（``hook_port_file``），不是「端口连得上」——连得上
的可能是别人的监听。同一时刻只保留一个会话，新的 ``start`` 先按 ``stop`` 流程关掉旧的。
Windows 上子进程被放进 Job Object（句柄关闭即终止），所以 Studio 被强杀时
子进程会跟着退出，而不是继续占着调试端口。
"""

import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from ._child import (
    ROOT,
    STOP_TIMEOUT,
    TAIL_LINES,
    TEMP_DIR,
    StderrTail,
    attach_job,
    close_job,
    read_port_file,
    spawn,
    terminate,
    warn_job_failed,
)
from .sanitize import sanitize

START_TIMEOUT = 10.0


class DebugManager:
    def __init__(self, extra_args=(), hook_dir=None, workspace=None):
        self.extra_args = list(extra_args)
        self.hook_dir = Path(hook_dir) if hook_dir else ROOT / "hooks" / "http_debug"
        # 子进程 cwd 是项目根：工作流里的相对路径落在项目里。
        self.workspace = str(Path(workspace or os.getcwd()).resolve())
        self._lock = threading.Lock()
        self._session = None
        self._closed = False
        self._warned_job = False

    @property
    def active(self):
        return self._session is not None

    def start(self, workflow):
        with self._lock:
            if self._closed:
                return {"ok": False, "errors": ["调试管理器已关闭"]}
            self._stop_locked()
            session = uuid.uuid4().hex
            token = secrets.token_urlsafe(16)
            TEMP_DIR.mkdir(parents=True, exist_ok=True)
            # 父进程被强杀时这两个文件会残留（进程内来不及清理）；下次 start 用新文件名
            path = TEMP_DIR / f"debug_{session}.json"
            path.write_text(json.dumps(workflow, ensure_ascii=False), encoding="utf-8")
            port_path = TEMP_DIR / f"debug_{session}.port"

            command = [
                sys.executable,
                "-m",
                "iceengine",
                "run",
                "--hook",
                str(self.hook_dir),
                # 放在其他 -e 之前：用户自己的 -e workspace=... 仍能覆盖
                "-e",
                f"workspace={self.workspace}",
                *self.extra_args,
                # 端口由钩子 bind 时分配、写进 port_path；Studio 不自己挑端口，
                # 否则端口被别人的监听占住时会把别人的钩子当成就绪。
                "-e",
                "hook_port=0",
                "-e",
                f"hook_port_file={port_path}",
                "-e",
                f"hook_token={token}",
                str(path),
            ]
            try:
                process = spawn(command, self.workspace)
            except OSError as exc:
                path.unlink(missing_ok=True)
                return self._fail_start(f"调试子进程启动失败：{exc}")

            state = _Session(session, port_path, path, process)
            # 先建读线程再发布会话：attach_job 万一抛异常，stop() 也不会撞上 log=None
            state.log = StderrTail(process.stderr)
            self._session = state
            state.job, job_error = attach_job(process)
            if state.job is None and os.name == "nt" and not self._warned_job:
                self._warned_job = True
                warn_job_failed("调试", job_error)

            deadline = time.monotonic() + START_TIMEOUT
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    return self._fail_start(
                        f"调试子进程提前退出（exit code {process.returncode}）"
                    )
                if port_path.exists():
                    port, text = read_port_file(port_path)
                    if port is None:
                        return self._fail_start(
                            f"调试端口文件内容不是合法端口：{text!r}"
                        )
                    state.port = port
                    return {
                        "ok": True,
                        "session": session,
                        "port": port,
                        "token": token,
                    }
                time.sleep(0.05)
            return self._fail_start(
                f"调试子进程 {START_TIMEOUT:.0f} 秒内没有写出端口文件"
            )

    def stop(self, session):
        with self._lock:
            state = self._session
            if state is None or state.session != session:
                return {"ok": False, "errors": [f"未知调试会话：{session}"]}
            self._stop_locked()
            return {"ok": True}

    def shutdown(self):
        # 与在飞 start 共用这把锁：最坏要等 START_TIMEOUT（10 秒）才拿到锁。
        # 这是正确的（子进程最终会被关掉、不泄漏），代价只是 Ctrl+C 慢一点。
        with self._lock:
            self._closed = True
            self._stop_locked()

    # -- 内部 ------------------------------------------------------------
    def _fail_start(self, reason):
        state = self._session
        self._session = None
        tail = []
        if state is not None:
            terminate(state.process)
            close_job(state.job)
            state.log.close()
            tail = state.log.tail(TAIL_LINES)
            state.path.unlink(missing_ok=True)
            state.port_path.unlink(missing_ok=True)
        return {
            "ok": False,
            "errors": [sanitize(item, self.workspace) for item in [reason, *tail]],
        }

    def _stop_locked(self):
        state = self._session
        if state is None:
            return
        self._session = None
        if state.port is not None and state.process.poll() is None:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{state.port}/shutdown", data=b"", timeout=2
                ) as response:
                    response.read()
            except Exception:
                pass
        try:
            state.process.wait(timeout=STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            terminate(state.process)
        close_job(state.job)
        state.log.close()
        state.path.unlink(missing_ok=True)
        state.port_path.unlink(missing_ok=True)


class _Session:
    def __init__(self, session, port_path, path, process):
        self.session = session
        self.port = None  # 端口要等钩子写出 port_path 才知道
        self.port_path = port_path
        self.path = path
        self.process = process
        self.job = None
        self.log = None
