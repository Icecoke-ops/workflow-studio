"""图包落盘：解 zip、写图目录与工作区、按 UUID 读取、删除、启动扫描恢复。

图目录布局：``<GRAPHS_DIR>/<uuid>/{flow.json, plugins/, meta.json}``；
工作区是同级独立目录 ``<WORKSPACE_DIR>/<uuid>/``，图里用 ``${workspace}`` 读写。

zip 只允许根下 ``flow.json`` 与 ``plugins/``；解压前逐项校验成员名，
绝对路径、``..``、Windows 保留名、重复成员、未知顶层内容一律拒绝。
错误文案不带宿主机路径。
"""

import json
import re
import shutil
import uuid as uuid_mod
import zipfile
from datetime import datetime
from pathlib import Path

from . import config

FLOW = "flow.json"
PLUGINS = "plugins"
META = "meta.json"

_DRIVE = re.compile(r"^[A-Za-z]:")
_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class StoreError(Exception):
    """图包不合法或落盘失败。"""


def normalize_uuid(value):
    """UUID 文本规范化；不合法返回 None（同时挡住路径穿越）。"""
    try:
        return str(uuid_mod.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _reason(exc):
    """OSError / zip 异常转成不带宿主机路径的短原因。"""
    if isinstance(exc, zipfile.BadZipFile):
        return "zip 包损坏"
    if isinstance(exc, NotImplementedError):  # RuntimeError 子类，先判
        return "不支持的压缩方法"
    if isinstance(exc, RuntimeError):
        return "zip 包无法解压（可能已加密）"
    return getattr(exc, "strerror", None) or "文件读写失败"


def _member_name(name):
    """校验并规范化包内成员名；目录项返回 None。"""
    text = name.replace("\\", "/")
    if text.startswith("/") or _DRIVE.match(text):
        raise StoreError("包内成员路径不合法（不允许绝对路径）")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise StoreError("包内成员路径不合法（不允许 ..）")
    for part in parts:
        if any(ord(ch) < 32 for ch in part):
            raise StoreError("包内成员名含控制字符")
        if part.endswith(".") or part.endswith(" "):
            raise StoreError("包内成员名不能以点或空格结尾")
        if part.split(".")[0].lower() in _RESERVED:
            raise StoreError("包内成员名是 Windows 保留名")
    if not parts or text.endswith("/"):
        return None
    return "/".join(parts)


def _check_archive(archive):
    """校验包结构、成员名唯一性，并返回解析后的 flow 对象。"""
    members = archive.infolist()
    if len(members) > config.MAX_ZIP_MEMBERS:
        raise StoreError(f"包内成员数超过上限（{config.MAX_ZIP_MEMBERS}）")
    total = 0
    flow_bytes = None
    seen = set()
    for info in members:
        total += info.file_size
        if total > config.MAX_UNPACKED_BYTES:
            raise StoreError(f"解压后超过大小上限（{config.MAX_UNPACKED_BYTES} 字节）")
        rel = _member_name(info.filename)
        if rel is None:
            continue
        key = rel.lower()
        if key in seen:
            raise StoreError(f"包内成员重复：{rel}")
        seen.add(key)
        if rel == FLOW:
            flow_bytes = archive.read(info)
        elif rel.startswith(PLUGINS + "/"):
            continue
        else:
            raise StoreError("包内只允许 flow.json 与 plugins/（发现其它顶层内容）")
    if flow_bytes is None:
        raise StoreError("包内缺少 flow.json")
    try:
        flow = json.loads(flow_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StoreError(f"flow.json 不是合法的 UTF-8 JSON：{exc}") from exc
    if not isinstance(flow, dict):
        raise StoreError("flow.json 必须是 JSON 对象")
    return flow


def _extract(archive, dest):
    """按成员逐个解压；写入字节数再兜一次上限（防声明大小造假）。"""
    written = 0
    for info in archive.infolist():
        rel = _member_name(info.filename)
        if rel is None:
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, open(target, "wb") as output:
            while True:
                chunk = source.read(1 << 20)
                if not chunk:
                    break
                written += len(chunk)
                if written > config.MAX_UNPACKED_BYTES:
                    raise StoreError(
                        f"解压后超过大小上限（{config.MAX_UNPACKED_BYTES} 字节）"
                    )
                output.write(chunk)


class Store:
    """图目录与工作区的读写；uuid 一律先规范化，非法值当作不存在。"""

    def __init__(self, graphs_dir=None, workspace_dir=None):
        self.graphs_dir = (
            Path(graphs_dir) if graphs_dir is not None else config.GRAPHS_DIR
        )
        self.workspace_root = (
            Path(workspace_dir) if workspace_dir is not None else config.WORKSPACE_DIR
        )

    # -- 提交：锁外解包 + 锁内写完成标记 ---------------------------------
    def stage(self, zip_path):
        """校验并解包到最终图目录，不写 meta；返回 ``(uuid, flow)``。

        解包是慢操作，调用方必须在锁外执行；``finalize`` 才在锁内收尾。
        """
        source = Path(zip_path)
        if not source.is_file():
            raise StoreError("图包不存在")
        try:
            size = source.stat().st_size
        except OSError as exc:
            raise StoreError(f"读取图包失败：{_reason(exc)}") from exc
        if size > config.MAX_ZIP_BYTES:
            raise StoreError(f"图包超过大小上限（{config.MAX_ZIP_BYTES} 字节）")
        if not zipfile.is_zipfile(zip_path):
            raise StoreError("不是有效的 zip 包")

        graph_uuid = str(uuid_mod.uuid4())
        try:
            self.graphs_dir.mkdir(parents=True, exist_ok=True)
            (self.graphs_dir / graph_uuid).mkdir()
            with zipfile.ZipFile(zip_path) as archive:
                flow = _check_archive(archive)
                _extract(archive, self.graphs_dir / graph_uuid)
        except StoreError:
            self.discard(graph_uuid)
            raise
        except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
            self.discard(graph_uuid)
            raise StoreError(f"图包落盘失败：{_reason(exc)}") from exc
        return graph_uuid, flow

    def finalize(self, graph_uuid, flow, name=""):
        """写 meta.json（完成标记）并建工作区；锁内调用，必须快。"""
        key = normalize_uuid(graph_uuid)
        if key is None:
            raise StoreError("图编号不合法")
        flow_name = flow.get("name")
        meta = {
            "uuid": key,
            "name": name or (flow_name if isinstance(flow_name, str) else ""),
            "created_at": _now(),
            "status": "pending",
        }
        try:
            (self.graphs_dir / key / META).write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self.ensure_workspace(key)
        except OSError as exc:
            self.discard(key)
            raise StoreError(f"图包落盘失败：{_reason(exc)}") from exc
        return meta

    def discard(self, graph_uuid):
        """删掉一张图的图目录与工作区（幂等，提交失败时清理）。"""
        key = normalize_uuid(graph_uuid)
        if key is None:
            return
        shutil.rmtree(self.graphs_dir / key, ignore_errors=True)
        shutil.rmtree(self.workspace_root / key, ignore_errors=True)

    # -- 路径 ------------------------------------------------------------
    def graph_dir(self, graph_uuid):
        key = normalize_uuid(graph_uuid)
        return None if key is None else self.graphs_dir / key

    def workspace_dir(self, graph_uuid):
        key = normalize_uuid(graph_uuid)
        return None if key is None else self.workspace_root / key

    def ensure_workspace(self, graph_uuid):
        directory = self.workspace_dir(graph_uuid)
        if directory is None:
            return None
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    # -- 读取 ------------------------------------------------------------
    def load(self, graph_uuid):
        key = normalize_uuid(graph_uuid)
        if key is None:
            return None
        try:
            meta = json.loads(
                (self.graphs_dir / key / META).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict) or meta.get("uuid") != key:
            return None
        return meta

    def all(self):
        if not self.graphs_dir.is_dir():
            return []
        metas = []
        for entry in sorted(self.graphs_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            meta = self.load(entry.name)
            if meta is not None:
                metas.append(meta)
        return metas

    def cleanup(self):
        """删掉没有 meta.json 的半成品目录；只处理 UUID 形状的目录。"""
        if not self.graphs_dir.is_dir():
            return
        for entry in self.graphs_dir.iterdir():
            if not entry.is_dir() or normalize_uuid(entry.name) is None:
                continue
            if not (entry / META).is_file():
                shutil.rmtree(entry, ignore_errors=True)

    # -- 删除 ------------------------------------------------------------
    def delete(self, graph_uuid):
        directory = self.graph_dir(graph_uuid)
        if directory is None:
            return False
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise StoreError(f"删除图目录失败：{_reason(exc)}") from exc
        workspace = self.workspace_dir(graph_uuid)
        try:
            if workspace is not None:
                shutil.rmtree(workspace)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise StoreError(f"删除工作区失败：{_reason(exc)}") from exc
        return True
