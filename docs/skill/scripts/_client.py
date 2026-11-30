"""workflow-studio 脚本共用层：launcher 发现、项目 ID 解析、HTTP 调用、JSON 输出、退出码。

约定（所有 scripts/*.py 共用）：

- 项目一律用 ``--project <ID>`` 寻址：6 位大小写字母，从 ``project.py list`` 拿；
  脚本内部拿 ID 换服务地址，**从不输出 root**。
- stdout 只输出一个 JSON 对象（``ensure_ascii=False, indent=2``）；错误也是 JSON。
- 退出码：``0`` 成功；``1`` 业务失败（HTTP 200 + ``ok:false``、HTTP 错误、连接错误）；
  ``2`` 参数或用法错误。
- 只依赖标准库（``urllib`` / ``json`` / ``argparse``）。
"""

import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_LAUNCHER = "http://127.0.0.1:8765"
LAUNCHER_ENV = "WFS_LAUNCHER"
PROJECT_ENV = "WFS_PROJECT"  # 存项目 ID，不是路径
TIMEOUT = 120.0
HEALTH_TIMEOUT = 5.0


# ---- 错误与退出码 ----------------------------------------------------

class CliError(Exception):
    """脚本失败：``status`` 是 HTTP 状态码（没有 HTTP 响应时为 None）。"""

    code = 1

    def __init__(self, errors, status=None, code=None):
        super().__init__("；".join(errors) if isinstance(errors, list) else str(errors))
        self.errors = errors if isinstance(errors, list) else [str(errors)]
        self.status = status
        if code is not None:
            self.code = code


class UsageError(CliError):
    """参数或用法错误（退出码 2）。"""

    code = 2


class JsonArgumentParser(argparse.ArgumentParser):
    """argparse 的用法错误也走 JSON（``--help`` 仍然打印普通帮助）。"""

    def error(self, message):
        raise UsageError([message])


# ---- 参数与地址 ------------------------------------------------------

def launcher_url(args):
    """launcher 地址：``--launcher`` > ``WFS_LAUNCHER`` > http://127.0.0.1:8765。

    显式给了空串 / 纯空白算用法错误（不静默回退默认值）；漏写 scheme 自动补 ``http://``；
    含空白、控制字符、端口非数字、netloc 为空等畸形地址一律用法错误。
    """
    value = getattr(args, "launcher", None)
    if value is None:
        value = os.environ.get(LAUNCHER_ENV)
    if value is None:
        value = DEFAULT_LAUNCHER
    value = value.strip()
    if not value:
        raise UsageError(["缺少 --launcher 值（--launcher 或 WFS_LAUNCHER）"])
    if "://" not in value:
        value = "http://" + value
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise UsageError([f"--launcher 地址不合法：{value}（含空白或控制字符）"])
    try:
        parts = urllib.parse.urlsplit(value)
        parts.port  # 端口不是数字时抛 ValueError
    except ValueError as exc:
        raise UsageError([f"--launcher 地址不合法：{value}（{exc}）"]) from None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise UsageError([f"--launcher 地址不合法：{value}（需要 http://host[:port]）"])
    # scheme 统一小写（urllib 的 handler 只认小写），末尾斜杠去掉便于拼路径
    return (parts.scheme + "://" + value.split("://", 1)[1]).rstrip("/")


def project_id(args):
    """项目 ID：``--project`` > ``WFS_PROJECT``；大小写敏感，空值/含空白是用法错误。

    不校验长度与字母集：非法 ID 由 launcher 的 400 或查不到来体现（业务失败 rc1）。
    """
    value = getattr(args, "project", None)
    if value is None:
        value = os.environ.get(PROJECT_ENV)
    if value is None:
        raise UsageError(["缺少 --project（或环境变量 WFS_PROJECT，存项目 ID）"])
    value = value.strip()
    if not value:
        raise UsageError(["缺少 --project 值（--project 或 WFS_PROJECT）"])
    if any(ch.isspace() for ch in value):
        raise UsageError([f"--project 不是合法 ID：{value}（不能含空白）"])
    return value


def add_launcher(parser):
    parser.add_argument(
        "--launcher",
        default=None,
        help=f"launcher 地址（默认取 ${LAUNCHER_ENV}，再默认 {DEFAULT_LAUNCHER}）",
    )


def add_project(parser):
    parser.add_argument(
        "--project",
        default=None,
        help=f"项目 ID（6 位字母，从 project.py list 拿；默认取 ${PROJECT_ENV}）",
    )


def quote_path(path):
    """把项目内相对路径放进 query string。"""
    return urllib.parse.quote(path, safe="")


# ---- HTTP -----------------------------------------------------------

def _parse_body(raw):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _timeout_error(method, path, timeout):
    return CliError(
        [f"请求超时：{method} {path} 超过 {timeout:g} 秒还没有响应"], status=None
    )


def _request(base_url, method, path, payload=None, timeout=TIMEOUT):
    """发请求并返回 200 响应对象；非 200 / 连接失败 / 超时 / 非 JSON 抛 ``CliError``。

    ``timeout=None`` 表示不限时（``/api/run`` 这类同步阻塞接口用）。
    """
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        request = urllib.request.Request(base_url + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except TimeoutError:  # 含 socket.timeout
        raise _timeout_error(method, path, timeout) from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise _timeout_error(method, path, timeout) from None
        raise CliError([f"连不上 {base_url}：{exc.reason}"], status=None) from None
    except http.client.HTTPException as exc:  # BadStatusLine / InvalidURL 等协议层异常
        raise CliError([f"地址不可用：{base_url}（{exc}）"], status=None) from None
    except ValueError as exc:  # 地址不合法（urllib 的 InvalidURL 等），别漏到「脚本内部错误」
        raise CliError([f"地址不可用：{base_url}（{exc}）"], status=None) from None
    except OSError as exc:
        raise CliError([f"连不上 {base_url}：{exc}"], status=None) from None

    body = _parse_body(raw)
    if status != 200:
        errors = body.get("errors") if isinstance(body, dict) else None
        if not errors:
            text = raw.decode("utf-8", "replace").strip()
            errors = [text[:300] or f"HTTP {status}"]
        raise CliError(errors, status=status)
    if not isinstance(body, dict):
        raise CliError([f"{method} {path} 返回的不是 JSON 对象"], status=status)
    return body


def http_call(base_url, method, path, payload=None, timeout=TIMEOUT):
    """发一个 JSON 请求，返回响应对象；非 200 或显式 ``ok:false`` 抛 :class:`CliError`。

    ``/api/plugins`` 这类响应没有 ``ok`` 字段，按成功处理。
    """
    body = _request(base_url, method, path, payload, timeout)
    if body.get("ok") is False:
        raise CliError(body.get("errors") or ["ok=false"], status=200)
    return body


def http_call_raw(base_url, method, path, payload=None, timeout=TIMEOUT):
    """同 :func:`http_call`，但 HTTP 200 的 ``ok:false`` 原样返回（validate/run 要看完整响应）。"""
    return _request(base_url, method, path, payload, timeout)


# ---- 项目寻址（ID → 服务地址）----------------------------------------

def public_project(project):
    """只保留对外字段；root / pid 一律不输出。"""
    return {key: project.get(key) for key in ("id", "name", "port", "url")}


def project_ids(launcher):
    """当前 launcher 里已打开项目的 ID 列表。"""
    payload = http_call(launcher, "GET", "/api/projects")
    return [
        item.get("id")
        for item in payload.get("projects") or []
        if isinstance(item, dict)
    ]


def missing_project(pid, known):
    current = ", ".join(str(item) for item in known) or "无"
    return CliError(
        [f"没有 id 为 {pid} 的项目（当前：{current}）；用 project.py list 看可用 ID"]
    )


def project_url(launcher, pid):
    """用 ID 换项目服务地址；顺带 5 秒健康检查，服务卡死时所有命令都快速失败。"""
    payload = http_call(launcher, "GET", "/api/projects")
    projects = [item for item in payload.get("projects") or [] if isinstance(item, dict)]
    for item in projects:
        if item.get("id") == pid:
            url = item.get("url")
            if not url:
                raise CliError(["launcher 返回的项目没有 url"], status=200)
            http_call(url, "GET", "/api/health", timeout=HEALTH_TIMEOUT)
            return url
    raise missing_project(pid, [item.get("id") for item in projects])


def project_base(args):
    """``--project`` → 项目服务地址；需要项目服务的命令统一从这里进。"""
    return project_url(launcher_url(args), project_id(args))


# ---- 本地文件与 TARGET ----------------------------------------------

def read_local_text(path):
    """读本地 UTF-8 文本，只给 ``--from`` 上传用；不写任何本地文件。"""
    try:
        with open(path, "r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except OSError as exc:
        raise UsageError([f"读不了本地文件 {path}：{exc}"]) from None
    except UnicodeDecodeError as exc:
        raise UsageError([f"本地文件不是 UTF-8：{path}（{exc}）"]) from None


def resolve_workflow(base_url, target):
    """读项目内 TARGET 的文本；TARGET 只接受项目内相对路径。"""
    stat = http_call(base_url, "GET", "/api/stat?path=" + quote_path(target))
    if stat.get("kind") != "file":
        raise CliError([f"项目内不是文件：{target}"], status=200)
    payload = http_call(base_url, "GET", "/api/file?path=" + quote_path(target))
    text = payload.get("text")
    if text is None:
        raise CliError([f"项目内文件不是文本：{target}"], status=200)
    return text


# ---- 输出与入口 ------------------------------------------------------

def emit(payload):
    """把结果打印成 JSON（UTF-8，缩进 2）。下游提前关管道时按 BrokenPipeError 抛出。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()  # 不显式 flush 的话错误会拖到解释器退出时才炸
    except OSError as exc:  # Windows 上关闭的管道可能是 Errno 22 而不是 BrokenPipe
        raise BrokenPipeError(str(exc)) from None


def _error_payload(exc):
    return {"ok": False, "status": exc.status, "errors": exc.errors}


def _broken_pipe_exit():
    """下游提前关掉 stdout：把 stdout 指向 devnull，避免解释器退出时再打 traceback。"""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except (OSError, ValueError):
        pass


def entry(parser, handler):
    """解析参数、执行 handler、按约定输出并返回退出码；脚本用 ``sys.exit(entry(...))``。"""
    try:
        return _entry(parser, handler)
    except BrokenPipeError:
        _broken_pipe_exit()
        return 1


def _entry(parser, handler):
    try:
        args = parser.parse_args()
        payload = handler(args)
    except UsageError as exc:
        emit(_error_payload(exc))
        return 2
    except CliError as exc:
        emit(_error_payload(exc))
        return exc.code
    except Exception as exc:  # 未预期错误也要是 JSON，不能吐 traceback 给智能体
        emit({"ok": False, "status": None, "errors": [f"脚本内部错误：{exc}"]})
        return 1
    if payload is None:  # 命令已经自己写了 stdout（例如 flow.py get）
        return 0
    emit(payload)
    return 0 if payload.get("ok", True) else 1
