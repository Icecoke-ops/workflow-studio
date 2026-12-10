"""发布到运行平台：把当前图与磁盘上的插件打成 zip，POST 平台 ``/api/graphs``。

Studio 与平台之间只有这一个 HTTP 调用：平台不 import Studio，Studio 不 import 平台。
zip 是平台契约的唯一载体：根下 ``flow.json``（图定义）+ ``plugins/``（插件目录）。
平台 worker **只加载包内 ``plugins/``**（不读仓库全局目录），所以这里按磁盘重扫
全局与项目两个插件根，把目录插件全部装进去——只扫目录不 import 插件代码，
不用 Studio 启动时的注册表快照（新建的插件下一次发布就能进包）。

错误文案由调用方统一过 :func:`studio.sanitize.sanitize`。
"""

import http.client
import io
import json
import os
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from iceengine.public import DEFAULT_DIR, name_conflict_message, scan_plugin_root

DEFAULT_PLATFORM_URL = "http://127.0.0.1:8680"
MAX_ZIP_BYTES = 20 * 1024 * 1024  # 与平台 config.MAX_ZIP_BYTES 一致
PLATFORM_TIMEOUT = 60.0
FLOW_NAME = "flow.json"
PLUGIN_ROOT = "plugins"
TIMEOUT_UNKNOWN = "平台接收超时，结果未知（平台可能已受理，重试前请先确认）"
CONNECT_TIMEOUT_UNKNOWN = "平台连接超时，结果未知（请求可能已发出，重试前请先确认）"


class PublishError(Exception):
    """发布失败；消息直接给人看。"""


def platform_url():
    """平台地址只在这里定义；部署与测试都通过环境变量改。"""
    return (os.environ.get("STUDIO_PLATFORM_URL") or DEFAULT_PLATFORM_URL).rstrip("/")


def publish(project, flow):
    """打包项目内的 ``flow`` 与磁盘插件并提交，返回平台的 ``{uuid, status}``。"""
    path = project.resolve(flow)  # 项目内相对路径；越界由 ProjectError 拒绝
    if not path.is_file():
        raise PublishError(f"图文件不存在：{flow}")
    return _post(_build_zip(path, _plugin_dirs(project)))


def _plugin_dirs(project):
    """按磁盘重扫插件根（全局 + 项目），返回 ``[(包名, 目录)]``。

    只认含 ``components.py`` 的子目录（与引擎扫描口径一致）；同一物理目录只打
    一份，同名不同目录按注册表的口径报冲突。目录在启动后被删/改名不影响这里。
    """
    found = {}
    by_name = {}
    for root in (DEFAULT_DIR, Path(project.root) / PLUGIN_ROOT):
        if not root.is_dir():
            continue
        try:
            scanned = scan_plugin_root(root)
        except OSError as exc:
            raise PublishError(f"读取插件目录失败：{_reason(exc)}") from None
        if scanned is None:
            continue
        for path in scanned[0]:
            try:
                key = os.path.normcase(str(path.resolve()))
            except (OSError, RuntimeError) as exc:
                raise PublishError(f"读取插件目录失败：{_reason(exc)}") from None
            if key in found:
                continue
            if path.name in by_name and by_name[path.name] != key:
                raise PublishError(name_conflict_message(path.name))
            by_name[path.name] = key
            found[key] = (path.name, path)
    return list(found.values())


def _build_zip(flow_path, plugins):
    """``flow.json`` 用原文件字节（平台按 utf-8-sig 解码），插件按目录逐个写。

    写入前累计未压缩大小：超过上限立即失败，不把超大文件读进内存。
    """
    try:
        flow_bytes = flow_path.read_bytes()
    except OSError as exc:
        raise PublishError(f"读取图文件失败：{_reason(exc)}") from None
    total = len(flow_bytes)
    if total > MAX_ZIP_BYTES:
        raise PublishError(f"图包超过平台大小上限（{MAX_ZIP_BYTES} 字节）")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(FLOW_NAME, flow_bytes)
        for name, source in plugins:
            total = _add_tree(archive, source, name, total)
    body = buffer.getvalue()
    if len(body) > MAX_ZIP_BYTES:
        raise PublishError(f"图包超过平台大小上限（{MAX_ZIP_BYTES} 字节）")
    return body


def _add_tree(archive, source, package, total):
    prefix = f"{PLUGIN_ROOT}/{package}/"
    if not source.is_dir():
        raise PublishError(f"插件目录不存在：{package}")
    for item in _iter_files(source):
        try:
            total += item.stat().st_size
        except OSError as exc:
            raise PublishError(f"读取插件 {package} 失败：{_reason(exc)}") from None
        if total > MAX_ZIP_BYTES:
            raise PublishError(f"图包超过平台大小上限（{MAX_ZIP_BYTES} 字节）")
        try:
            archive.write(item, prefix + item.relative_to(source).as_posix())
        except OSError as exc:
            raise PublishError(f"打包插件 {package} 失败：{_reason(exc)}") from None
    return total


def _iter_files(source):
    """逐层遍历插件目录；符号链接与 junction 一律跳过，不把项目外的文件打进包。"""
    stack = [source]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as scanned:
                entries = sorted(scanned, key=lambda entry: entry.name)
        except OSError as exc:
            raise PublishError(f"读取插件目录失败：{_reason(exc)}") from None
        for entry in entries:
            path = Path(entry.path)
            if entry.name == "__pycache__" or entry.is_symlink() or _is_junction(path):
                continue
            if entry.is_dir():
                stack.append(path)
            elif entry.is_file() and path.suffix != ".pyc":
                yield path


def _is_junction(path):
    """Windows junction 不是 symlink，单独判；读不出属性时按链接处理（宁可不打包）。"""
    try:
        return path.is_junction()
    except OSError:
        return True


def _post(body):
    url = platform_url()
    try:
        request = urllib.request.Request(
            url + "/api/graphs",
            data=body,
            headers={"Content-Type": "application/zip"},
            method="POST",
        )
    except ValueError as exc:
        raise PublishError(f"平台地址不合法：{url}（{exc}）") from None
    try:
        with urllib.request.urlopen(request, timeout=PLATFORM_TIMEOUT) as response:
            code = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = _error_text(exc.read())
        raise PublishError(detail or f"平台响应异常（HTTP {exc.code}）") from None
    except TimeoutError:  # 读响应阶段超时：请求已经发出
        raise PublishError(TIMEOUT_UNKNOWN) from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):  # 连接/等待响应阶段超时
            raise PublishError(CONNECT_TIMEOUT_UNKNOWN) from None
        raise PublishError(f"无法连接平台 {url}：{_reason(exc)}") from None
    except http.client.HTTPException as exc:  # BadStatusLine / RemoteDisconnected
        raise PublishError(f"平台响应异常（{type(exc).__name__}），结果未知") from None
    except OSError as exc:
        raise PublishError(f"平台连接中断：{_reason(exc)}（结果未知）") from None
    meta = _meta(raw)
    if meta is None:
        raise PublishError(f"平台响应缺少 uuid/status（HTTP {code}）")
    return meta


def _meta(raw):
    """平台的 201 载荷：``{"uuid": ..., "status": ...}``。"""
    payload = _json(raw)
    uuid = payload.get("uuid") if payload else None
    status = payload.get("status") if payload else None
    if not isinstance(uuid, str) or not uuid:
        return None
    if not isinstance(status, str) or not status:
        return None
    return {"uuid": uuid, "status": status}


def _error_text(raw):
    """平台的错误形状：``{"ok": false, "error": "..."}``；取不到原文返回空串。"""
    payload = _json(raw)
    error = payload.get("error") if payload else None
    return error if isinstance(error, str) else ""


def _json(raw):
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _reason(exc):
    """连接/读写异常转成一句可读原因；不带 traceback。"""
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if exc.reason is not None else exc
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
