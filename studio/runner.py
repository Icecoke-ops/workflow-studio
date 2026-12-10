"""在子进程里执行引擎：一次 ``run`` / ``validate`` 一个进程。

父进程只负责起进程、收 stderr 尾巴、读结果文件、统计 CPU/内存；工作流代码在子进程里
跑，崩溃、内存和 ``os.environ`` 都带不走 Studio。引擎的 ``--json-out`` 把结果原子写进
临时文件：校验失败、执行失败都写，进程崩溃则不写——这时由这里组装统一的崩溃信封。
"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from ._child import (
    TAIL_LINES,
    TEMP_DIR,
    StderrTail,
    attach_job,
    close_handle,
    close_job,
    open_query,
    process_usage,
    spawn,
    terminate,
    warn_job_failed,
)
from .sanitize import sanitize

_REPORT_FIELDS = ("errors", "warnings", "order")

# 秒：单次 run / validate 的上限，与 wfplatform.config.RUN_TIMEOUT 对齐。
# 没有上限的话，一个死循环节点会让 Studio 的 run 锁永久卡住。
RUN_TIMEOUT = 300


class EngineRunner:
    """一个项目一个实例；``execute`` 可并发调用，调用方决定要不要串行。"""

    def __init__(self, workspace, extra_args=()):
        self.workspace = str(Path(workspace).resolve())
        self.extra_args = list(extra_args)  # -e 等透传参数，与调试子进程同一套
        self._warned_job = False

    def execute(self, command, workflow):
        """跑 ``iceengine {command}``；返回引擎写出的载荷（run 额外带 ``resources``）。"""
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex
        path = TEMP_DIR / f"{command}_{tag}.json"
        result_path = TEMP_DIR / f"{command}_{tag}.out.json"
        path.write_text(json.dumps(workflow, ensure_ascii=False), encoding="utf-8")
        command_line = [
            sys.executable,
            "-m",
            "iceengine",
            command,
            str(path),
            "--json-out",
            str(result_path),
            "--lenient",
            *_plugin_args(self.workspace),
            *self.extra_args,
        ]

        process = handle = job = log = None
        try:
            try:
                process = spawn(command_line, self.workspace)
            except OSError as exc:
                return _sanitize_payload(
                    _failure(command, [f"子进程启动失败：{exc}"], None),
                    self.workspace,
                )
            handle = open_query(process.pid)
            job, job_error = attach_job(process)
            if job is None and os.name == "nt" and not self._warned_job:
                self._warned_job = True
                warn_job_failed("工作流", job_error)
            log = StderrTail(process.stderr)
            try:
                process.wait(timeout=RUN_TIMEOUT)
            except subprocess.TimeoutExpired:
                terminate(process)  # 返回前确保子进程已经退出
                log.close()  # 先等 stderr 读完，尾巴才是完整的
                return _sanitize_payload(
                    _failure(
                        command,
                        [
                            f"执行超时（{RUN_TIMEOUT:g} 秒），子进程已终止",
                            *log.tail(TAIL_LINES),
                        ],
                        _resources(process.pid, process_usage(handle)),
                    ),
                    self.workspace,
                )
            usage = process_usage(handle)
            payload = _load_result(result_path, command)
            if payload is None:
                log.close()  # 先等 stderr 读完，尾巴才是完整的
                payload = _failure(
                    command,
                    [
                        f"子进程异常退出（exit {process.returncode}）",
                        *log.tail(TAIL_LINES),
                    ],
                    _resources(process.pid, usage),
                )
            elif command == "run":
                payload["resources"] = _resources(process.pid, usage)
            return _sanitize_payload(payload, self.workspace)
        finally:
            if process is not None:
                terminate(process)
                close_job(job)
                close_handle(handle)
                if log is not None:
                    log.close()
            path.unlink(missing_ok=True)
            result_path.unlink(missing_ok=True)


def _plugin_args(workspace):
    """项目 plugins/ 每次执行时重扫：新建的插件目录下一次 run 就能用上。"""
    plugin_dir = Path(workspace) / "plugins"
    return ["--plugins-dir", str(plugin_dir)] if plugin_dir.is_dir() else []


def _load_result(path, command):
    """读 ``--json-out``；不存在、不是 JSON 对象、形状不对都算崩溃。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        return None
    if any(not isinstance(payload.get(key), list) for key in _REPORT_FIELDS):
        return None
    if command == "run":
        nodes = payload.get("nodes")
        if not isinstance(nodes, list) or not all(
            isinstance(node, dict) for node in nodes
        ):
            return None
    return payload


def _resources(pid, usage):
    return None if usage is None else {"pid": pid, **usage}


def _failure(command, errors, resources):
    """崩溃与起进程失败共用的失败信封：回 ``ok:false`` 而不是 500。

    起进程就失败（Python 找不到、项目目录被删……）也走这里：客户端拿到可展示的
    原因，而不是「服务器内部错误」。崩溃时没有结果文件，已完成节点一并丢失，
    这是子进程执行的既定代价。
    """
    payload = {"ok": False, "errors": errors, "warnings": [], "order": []}
    if command == "run":
        payload["nodes"] = []
        payload["resources"] = resources
    return payload


def _sanitize_payload(payload, project_root):
    """错误文本脱敏后再交回 server；outputs / order / warnings 是数据，不动。"""
    errors = payload.get("errors")
    if isinstance(errors, list):
        payload["errors"] = [
            sanitize(item, project_root) if isinstance(item, str) else item
            for item in errors
        ]
    for node in payload.get("nodes") or []:
        if isinstance(node, dict) and isinstance(node.get("error"), str):
            node["error"] = sanitize(node["error"], project_root)
    return payload
