"""每图一个目录的运行记录：读取、摘要、保留清理、删除。

写者是 ``hooks/run_log``（一次运行一个 ``<run_id>.json``，原子写），平台只读不写；
两边唯一的共同语言是记录格式（``docs/CONTRACT.md`` §10），谁也不 import 谁。
本模块只依赖 :mod:`wfplatform.config` 与 :mod:`wfplatform.redact`，不 import
``engine``，也不 import 写它的钩子。

**为什么不是一个图一个 JSONL**：同一张图可能同时存在多个子进程（每次 ``init``
起一个新进程，``python -m wfplatform run`` 也会另起一个），两个进程追加同一个文件
会互相吃内容，清理方的原子重写更会和追加撞。一次运行一个文件之后，清理只是
「挑文件删」，不重写任何文件，也就没有丢行的问题。

**容错原则**（这些是事后数据，读不出来就当没有）：

- 目录不存在、空目录 → 空结果，不是错误；
- 单个文件坏 JSON、不是对象 → 跳过，不抛；``trim`` 也不删它（写者用临时文件
  + ``os.replace``，正常不会留下半截文件，删掉反而可能踩到别人正在写的东西）；
- 字段不合规的记录整条跳过，当它没写过：``run_id`` 必须是非空字符串且能安全当
  文件名（坏 ``run_id`` 会让前端的行 key 变成 ``null``，还可能两行撞 key），
  ``started_at`` 必须能解析成**带时区**的时刻（解析不了就既排不了序、也算不了
  保留期）。跳过的文件不删——写者可能正在写，删它不如留着。

**脱敏口径（读出口、带名字的占位符）**：落盘文件不脱敏——那是本机文件，契约 §10
明确写者不脱敏路径；脱敏放在读出口。``summaries()`` 与 ``find()`` 返回前把每个
字符串都过一遍 :func:`wfplatform.redact.scrub_paths`：图工作区 ``<workspace>``、
图目录 ``<graph>``、仓库根 ``<studio>``、用户主目录 ``<home>``，其余盘符 / UNC /
``~/`` 路径一律 ``<path>``——与 ``docs/skill/references/platform.md`` 一致；与 Studio
的词表不完全相同（Studio 另有 ``<project>`` / ``<python>``）。词表只一份，在
:mod:`wfplatform.redact`。``read_all()`` **不脱敏**：它给平台内部用（清理、诊断）。

执行子进程的错误文案（``worker.scrub``）走同一套带名字的占位符（见
``platform.md``）；``/api`` 响应的统一兜底出口在 ``PlatformHandler._json``。
需要“已知目录换名字”的调用方传 ``scrub=redactor(...)`` 即可。
"""

import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config
from .redact import scrub_json


# 摘要只回这几个字段；完整记录（含 input/output）只在单条详情里给。
SUMMARY_KEYS = ("run_id", "status", "started_at", "duration_ms", "label")

# run_id 直接拼文件名（``<run_id>.json``），先挡住分隔符、``..`` 与怪字符，
# 否则详情接口能被读走别的文件。
_RUN_ID = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,127}$")


def dir_for(graph_uuid):
    """一张图的记录目录 ``<RUNS_DIR>/<uuid>``；``graph_uuid`` 需先规范化。"""
    return config.RUNS_DIR / str(graph_uuid)


def read_all(directory):
    """目录里全部记录，按 ``started_at`` 升序；坏文件跳过，目录不存在返回 ``[]``。

    **不脱敏**（内部用）；对外出口是 :func:`summaries` / :func:`find`。
    """
    return _records(directory)


def summaries(directory, limit, before=None, scrub=None):
    """运行摘要，新到旧，每条只有 :data:`SUMMARY_KEYS` 五个字段。

    ``limit`` 是非负整数（``None`` 表示不限）；``before`` 给 ``run_id`` 时从那条
    之后（更旧的一侧）开始取，用于翻页，该 ``run_id`` 不存在就当作从头取。
    字段不合规的记录（见 :func:`_usable`）在读取时就被跳过，不会出现在结果里。
    返回前已按本模块口径脱敏。

    ``scrub`` 可选：一个 ``(text) -> text`` 的脱敏函数，给了就用它替通用口径
    （``platform.server`` 传 :func:`wfplatform.redact.redactor` 绑好这张图的目录与
    工作区，于是 ``source`` 变成 ``<graph>/flow.json`` 这样）。
    """
    # 内部按升序收，倒过来就是「新到旧」。
    records = list(reversed(_records(directory)))
    if isinstance(before, str) and before:
        for index, record in enumerate(records):
            if record.get("run_id") == before:
                records = records[index + 1 :]
                break
    if limit is not None:
        records = records[: max(int(limit), 0)]
    return [
        scrub_json({key: record.get(key) for key in SUMMARY_KEYS}, scrub)
        for record in records
    ]


def find(directory, run_id, scrub=None):
    """一条完整记录（已脱敏）；没有、``run_id`` 不合形（含路径分隔符）、记录本身不合规
    （缺 ``run_id``、``started_at`` 解析不了）都返回 ``None``，由调用方回 404。"""
    if not isinstance(run_id, str) or _RUN_ID.match(run_id) is None:
        return None
    record = _load(Path(directory) / f"{run_id}.json")
    return None if record is None else scrub_json(record, scrub)


def trim(
    directory,
    days=config.RUN_LOG_RETENTION_DAYS,
    max_records=config.RUN_LOG_MAX_RECORDS,
):
    """保留清理：按 ``started_at`` **删整份文件**，不重写任何文件。

    先删超过 ``days`` 天的，再在剩下的里面按「新到旧」保留最近 ``max_records`` 个。
    ``days`` / ``max_records`` 给 ``None`` 表示该项不限。坏文件不参与计数也不删。
    目录不存在、空目录直接返回；只有真的删不动（``OSError``）才抛给调用方。
    """
    files = _files(directory)
    if not files:
        return
    now = datetime.now(timezone.utc)
    horizon = None if days is None else now - timedelta(days=days)
    kept = []  # (排序键, 文件)
    for file in files:
        record = _load(file)
        if record is None:
            continue
        if horizon is not None and _stamp(record) < horizon:
            _remove(file)
            continue
        kept.append((_order_key(record), file))
    if max_records is not None:
        limit = max(int(max_records), 0)
        if len(kept) > limit:
            kept.sort(key=lambda item: item[0])
            for _, file in kept[: len(kept) - limit]:
                _remove(file)


def drop(directory):
    """整目录删掉；本来就不存在不算错。"""
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        pass


# -- 内部 ----------------------------------------------------------------
def _records(directory):
    """目录里的全部记录（原样，不脱敏），按 ``started_at`` 升序。"""
    records = []
    for file in _files(directory):
        record = _load(file)
        if record is not None:
            records.append(record)
    return sorted(records, key=_order_key)


def _files(directory):
    """目录里的记录文件；目录不存在返回 ``[]``，只认 ``*.json`` 普通文件。"""
    try:
        entries = list(Path(directory).iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    return sorted(
        entry for entry in entries if entry.suffix == ".json" and entry.is_file()
    )


def _load(file):
    """读一个记录文件；不存在、坏 JSON、不是对象、字段不合规一律返回 ``None``（不抛）。"""
    try:
        text = file.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError):
        return None
    try:
        record = json.loads(text)
    except ValueError:
        return None
    return record if _usable(record) else None


def _usable(record):
    """这条记录能不能交付：``run_id`` 合形且 ``started_at`` 是带时区的时刻。

    列表 / 详情只回得出来的数据：坏 ``run_id`` 会变成前端的 ``null`` 行 key，
    坏 ``started_at`` 排不了序也算不了保留期，都不是“事后数据，读不出来就当没有”
    能糊过去的形状——整条跳过。
    """
    if not isinstance(record, dict):
        return False
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or _RUN_ID.match(run_id) is None:
        return False
    return _stamp(record) is not None


def _remove(file):
    try:
        file.unlink()
    except FileNotFoundError:
        pass


def _stamp(record):
    """``started_at`` 转成带时区的时刻；缺失、非字符串、解析不了、没时区一律 ``None``。"""
    value = record.get("started_at")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _order_key(record):
    """排序键：``started_at``（进来的记录都带时区）；同一时刻按 ``run_id`` 稳定。"""
    return (_stamp(record), record["run_id"])
