"""固定端口落地页服务：管理项目子进程、浏览服务端目录、发单文件静态页。

    python -m studio [--port 8765]

只监听 127.0.0.1。项目进程由本进程 spawn（``python -m studio --serve DIR``），
每个项目一个子进程，launcher 退出时一起结束。
"""

import argparse
import os
import secrets
import string
import subprocess
import sys
import threading
import time
import traceback
import uuid
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import BIND_FAILED_EXIT, __version__
from ._child import NO_WINDOW, ROOT, TEMP_DIR, read_port_file, terminate
from ._http import HTML_TYPE, StudioHTTPHandler, fail, ok, query_path
from .launcher_contract import (
    LauncherApi,
    LauncherError,
    check_close,
    check_dirs,
    check_health,
    check_project_result,
    check_projects,
)

LANDING = Path(__file__).resolve().parent / "landing" / "index.html"
START_TIMEOUT = 10.0
STOP_TIMEOUT = 10.0  # 项目服务是完整进程：先自己收尾，比一次 run 给得宽
RESTART_ATTEMPTS = 10
RESTART_DELAY = 0.1
ID_LENGTH = 6


class ProjectNotFound(Exception):
    """请求里的 id 当前没有对应项目。"""


class Launcher(LauncherApi):
    def __init__(self, base_url=None):
        self.base_url = base_url  # 绑定端口后由 main 填入
        self._lock = threading.Lock()
        self._projects = {}  # normcase(root) -> entry；ID 就在 entry 里

    # -- 业务 ------------------------------------------------------------
    def health(self):
        return check_health({"ok": True})  # 落地页只认 {"ok": true} 这个最小形状

    def projects(self):
        with self._lock:
            self._prune_locked()
            entries = [self._public(item) for item in self._projects.values()]
        return check_projects(ok(projects=entries))

    def open_project(self, path):
        root = str(Path(path).resolve())
        with self._lock:
            self._prune_locked()
            entry = self._projects.get(_key(root))
            if entry is not None:
                return check_project_result(ok(project=self._public(entry)))
            project_id = _new_id({item["id"] for item in self._projects.values()})
            entry, errors, _ = self._spawn_locked(root, None, project_id)
        if entry is None:
            return check_project_result(fail(errors, project=None))
        return check_project_result(ok(project=self._public(entry)))

    def close_project(self, project_id):
        with self._lock:
            entry = self._take_locked(project_id)
            self._stop_locked(entry)
        return check_close(ok())

    def restart_project(self, project_id):
        with self._lock:
            entry = self._take_locked(project_id)
            port = entry["port"]
            path = entry["root"]
            self._stop_locked(entry)
            for attempt in range(RESTART_ATTEMPTS):
                new_entry, errors, retryable = self._spawn_locked(
                    path, port, project_id
                )
                if new_entry is not None:
                    return check_project_result(ok(project=self._public(new_entry)))
                # 只有端口还没放出来才重试；其它失败立刻回真实原因
                if not retryable:
                    return check_project_result(fail(errors, project=None))
                if attempt + 1 < RESTART_ATTEMPTS:
                    time.sleep(RESTART_DELAY)
            return check_project_result(
                fail(["端口被占用，重启失败"], project=None)
            )

    def dirs(self, path):
        if not path:
            if os.name == "nt":
                drives = sorted(os.listdrives(), key=str.casefold)
                return check_dirs(
                    ok(
                        path="",
                        parent=None,
                        entries=[
                            {"name": drive.rstrip("\\/"), "path": drive}
                            for drive in drives
                        ],
                    )
                )
            path = "/"
        target = Path(path)
        if not target.is_dir():
            return check_dirs(fail([f"目录不存在或不是目录：{path}"]))
        entries = []
        try:
            with os.scandir(target) as scanned:
                for item in scanned:
                    try:
                        if not item.is_dir():
                            continue
                    except OSError:
                        continue
                    entries.append({"name": item.name, "path": item.path})
        except OSError as exc:
            return check_dirs(
                fail([f"无法读取目录 {path}：{exc.strerror or exc}"])
            )
        entries.sort(key=lambda item: item["name"].casefold())
        return check_dirs(
            ok(
                path=str(target),
                parent=_parent_of(target),
                entries=entries,
            )
        )

    def shutdown(self):
        with self._lock:
            for entry in list(self._projects.values()):
                self._stop_locked(entry)
            self._projects.clear()

    # -- 子进程 ----------------------------------------------------------
    def _spawn_locked(self, root, port, project_id):
        """起一个项目服务并等它写出端口文件。

        返回 ``(entry, errors, retryable)``；``entry`` 为 None 表示没起来，
        ``retryable`` 由子进程退出码判断（``BIND_FAILED_EXIT`` = 端口没抢到、
        值得重试），不看日志文案。成功后条目进 root 表。
        """
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        port_file = TEMP_DIR / f"project_{tag}.port"
        log_path = TEMP_DIR / f"project_{tag}.log"
        command = [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "studio",
            "--serve",
            root,
            "--port",
            str(port or 0),
            "--port-file",
            str(port_file),
            "--launcher",
            self.base_url,
        ]
        handle = log_path.open("w", encoding="utf-8")
        try:
            process = subprocess.Popen(
                command,
                cwd=str(ROOT),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                creationflags=NO_WINDOW,
            )
        except OSError as exc:
            _cleanup(port_file, log_path)
            return None, [f"项目子进程启动失败：{exc}"], False
        finally:
            handle.close()

        error, retryable = None, False
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if process.poll() is not None:
                error = f"项目子进程提前退出（exit code {process.returncode}）"
                retryable = process.returncode == BIND_FAILED_EXIT
                break
            actual, text = read_port_file(port_file)
            if actual is not None:
                port_file.unlink(missing_ok=True)
                entry = {
                    "id": project_id,
                    "root": root,
                    "name": Path(root).name or root,
                    "port": actual,
                    "pid": process.pid,
                    "url": f"http://127.0.0.1:{actual}",
                    "process": process,
                    "log": log_path,
                }
                self._projects[_key(root)] = entry
                return entry, [], False
            if text:
                # 文件写出来了但不是端口：再等也不会变，立刻收掉别白等 10 秒
                error = f"端口文件内容不是合法端口：{text!r}"
                break
            time.sleep(0.05)

        terminate(process, STOP_TIMEOUT)
        tail = _tail(log_path)
        _cleanup(port_file, log_path)
        reason = error or f"项目子进程 {START_TIMEOUT:.0f} 秒内没有写出端口文件"
        return None, [reason, *tail], retryable

    def _stop_locked(self, entry):
        terminate(entry["process"], STOP_TIMEOUT)
        _cleanup(entry["log"])

    def _take_locked(self, project_id):
        """按 ID 找到条目并从 root 表移除；未知 ID 是请求错误。"""
        entry = next(
            (item for item in self._projects.values() if item["id"] == project_id),
            None,
        )
        if entry is None:
            raise ProjectNotFound(f"没有 id 为 {project_id} 的项目")
        del self._projects[_key(entry["root"])]
        return entry

    def _prune_locked(self):
        for key, entry in list(self._projects.items()):
            if entry["process"].poll() is not None:
                _cleanup(entry["log"])
                del self._projects[key]

    @staticmethod
    def _public(entry):
        return {
            "id": entry["id"],
            "root": entry["root"],
            "name": entry["name"],
            "port": entry["port"],
            "pid": entry["pid"],
            "url": entry["url"],
        }


# ---- 工具 --------------------------------------------------------------

def _new_id(used):
    """6 位大小写字母；只要求在当前已打开的项目里唯一。"""
    while True:
        candidate = "".join(
            secrets.choice(string.ascii_letters) for _ in range(ID_LENGTH)
        )
        if candidate not in used:
            return candidate


def _key(root):
    return os.path.normcase(str(Path(root).resolve()))


def _tail(path, lines=20):
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


def _cleanup(*paths):
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _parent_of(path):
    parent = path.parent
    return None if parent == path else str(parent)


# ---- 传输层 ------------------------------------------------------------

class LauncherServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(self, address, service):
        self.service = service
        super().__init__(address, LauncherHandler)

    def server_close(self):
        self.service.shutdown()
        super().server_close()


class LauncherHandler(StudioHTTPHandler):
    server_version = f"Studio/{__version__}"
    max_body = 1024 * 1024  # 1 MiB

    def _handle_get(self):
        url = urlsplit(self.path)
        path = url.path
        service = self.server.service
        if path == "/api/health":
            self._send_json(HTTPStatus.OK, service.health())
        elif path == "/api/projects":
            self._send_json(HTTPStatus.OK, service.projects())
        elif path == "/api/fs/dirs":
            target = query_path(url)
            if target and not Path(target).is_dir():
                self._bad_request(f"目录不存在或不是目录：{target}")
                return
            self._send_json(HTTPStatus.OK, service.dirs(target))
        elif path == "/":
            self._serve_landing()
        else:
            self._not_found(path)

    def _handle_post(self):
        path = urlsplit(self.path).path
        if path not in (
            "/api/projects",
            "/api/projects/close",
            "/api/projects/restart",
        ):
            self._not_found(path)
            return
        payload = self._read_json()
        if payload is None:
            return
        service = self.server.service
        if path == "/api/projects":
            value = self._string_field(payload, "path")
            if value is None:
                return
            if not Path(value).is_dir():
                self._bad_request(f"目录不存在或不是目录：{value}")
                return
            self._send_json(HTTPStatus.OK, service.open_project(value))
            return
        project_id = self._string_field(payload, "id")
        if project_id is None:
            return
        try:
            if path == "/api/projects/close":
                result = service.close_project(project_id)
            else:
                result = service.restart_project(project_id)
        except ProjectNotFound as exc:
            self._bad_request(str(exc))
            return
        self._send_json(HTTPStatus.OK, result)

    # -- 错误 ------------------------------------------------------------
    def _on_error(self, exc):
        if isinstance(exc, LauncherError):
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, fail([str(exc)]))
        else:
            traceback.print_exc()
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR, fail(["服务器内部错误"])
            )

    def _serve_landing(self):
        try:
            body = LANDING.read_bytes()
        except OSError:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                fail(["落地页尚未构建：studio/landing/index.html"]),
            )
            return
        self._send_body(HTTPStatus.OK, HTML_TYPE, body)


# ---- 启动 --------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="studio", description=f"Studio 落地页与项目进程管理 v{__version__}"
    )
    parser.add_argument(
        "--port", type=int, default=8765, help="监听端口（默认 8765）"
    )
    args = parser.parse_args(argv)

    service = Launcher()
    try:
        server = LauncherServer(("127.0.0.1", args.port), service)
    except OSError as exc:
        print(f"[启动失败] 无法监听 127.0.0.1:{args.port}：{exc}", file=sys.stderr)
        return 1

    port = server.server_address[1]
    service.base_url = f"http://127.0.0.1:{port}"
    print(f"[studio] launcher 监听 http://127.0.0.1:{port}/ （Ctrl+C 停止）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    print("[studio] 已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
