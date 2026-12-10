"""hooks/run_log 官方钩子 + 运行记录格式 v1 的契约测试（docs/CONTRACT.md §9.8、§10）。

只按契约写，不按实现写：实现与契约不一致时留红，并在汇报里点名
「契约哪一条 / 实现哪一处」。

契约要点（本轮已改口径，别按旧版写）：
- 环境变量是 ``run_log_dir``，一轮运行 = 一个 ``<run_id>.json`` 文件，原子写，不追加；
- 记录是一行的 JSON 对象（§10 字段表），``v`` 为 1；
- 落盘不做路径脱敏（脱敏是读出口的事），只按键名脱敏 ``input.env``；
- **v1 边界**：校验/初始化阶段就失败的那一轮**不产生记录**（§10），记录只在真有运行时有；
- ``run_log_max_chars`` 默认跟 ``iceengine.preview.MAX_CHARS``（600）一致，只能往小调，
  所以截断用例必须把值设到 600 以下；
- 整条记录超 256 KiB 有两级降级：先把 ``output`` 的预览换成 ``"<过长，已省略>"``（端口名
  保留、``truncated=true``），再不行整条不写 + stderr 一行警告，**运行结果不受影响**；
- 钩子自己的配置键（``run_log_*``）不进记录（§9.8 裁定；落盘前的 env 里要剔掉）。

直接运行：python tests/test_run_log.py

验收用：WF_TEST_RUN_LOG_HOOK=<目录> 可以把套件指向一份 staging 钩子（默认用仓库
hooks/run_log），用来确认这些用例真的咬得住错误，而不是只能在正式实现上跑绿。
"""

import ast
import io
import json
import os
import re
import sys
import tempfile
from contextlib import redirect_stderr
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _entry in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from iceengine import hooks as hooks_mod
from iceengine import preview as preview_mod
from iceengine.errors import ExecutionError, HookError, ValidationFailed
from iceengine.registry import Registry
from iceengine.runner import execute, prepare, run_once, run as run_without_hook
from iceengine.workflow import validate

from _harness import (
    RUN_ID_RE,
    check,
    env_guard,
    expect_raises,
    node,
    run_cases,
    write_plugin,
)

# 仓库默认位置；验收 staging 钩子时可临时用 WF_TEST_RUN_LOG_HOOK 指过去，不设就是仓库里那份。
HOOK = Path(os.environ.get("WF_TEST_RUN_LOG_HOOK") or (ROOT / "hooks" / "run_log"))

# §10 表：一条记录恰好这些键（多一个少一个都算漂移）
RECORD_KEYS = {
    "v",
    "run_id",
    "status",
    "started_at",
    "duration_ms",
    "label",
    "source",
    "input",
    "output",
    "errors",
    "error",
    "truncated",
}

TRUNC_MARK = "…(截断)"
OMIT_MARK = "<过长，已省略>"
RECORD_LIMIT = 256 * 1024  # §10 二级降级阈值：整条记录序列化后的上限
REDACTED = "<redacted>"

# §9.8：钩子自己的配置键，不许出现在记录的 input.env 里
HOOK_CONFIG_KEYS = ("run_log_dir", "run_log_label", "run_log_source", "run_log_max_chars")

# §10 脱敏键名规则：命中即整值替换，大小写不敏感（照契约抄的正则）
SECRET_RE = re.compile(
    r"token|secret|password|passwd|credential|api_key|apikey|access_key", re.IGNORECASE
)


# ---------------------------------------------------------------------------
# 钩子是否已交付
# ---------------------------------------------------------------------------

def hook_path():
    """返回 hooks/run_log 路径（缺了就在加载时报错，不跳）。"""
    return str(HOOK)


# ---------------------------------------------------------------------------
# 临时插件：Echo / Chain / LongText / Marker / Saboteur / Boom
# ---------------------------------------------------------------------------

_PLUGIN_SOURCE = '''\
import shutil
from pathlib import Path

from iceengine.public import Component

PLUGIN_NAME = "rlg"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "运行记录测试"


class Echo(Component):
    name = "Echo"
    title = "回声"

    @staticmethod
    def config_schema():
        return {"tag": {"type": "string", "default": "v1"}}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        self.tag = config["tag"]

    def invoke(self):
        return {"value": self.tag}


class Chain(Component):
    name = "Chain"
    title = "链"

    @staticmethod
    def config_schema():
        return {"tag": {"type": "string", "default": "c"}}

    @staticmethod
    def input_schema():
        return {"value": {"types": ["num"], "required": True}}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        self.tag = config["tag"]

    def invoke(self, value):
        return {"value": f"{value}->{self.tag}"}


class LongText(Component):
    name = "LongText"
    title = "长文本"

    @staticmethod
    def config_schema():
        return {"chars": {"type": "integer", "default": 100}}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"text": {"type": "num"}}

    def __init__(self, config):
        self.chars = config["chars"]

    def invoke(self):
        return {"text": "A" * self.chars}


class Marker(Component):
    name = "Marker"
    title = "落标记"

    @staticmethod
    def config_schema():
        return {"path": {"type": "string", "default": ""}}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        self.path = config["path"]

    def invoke(self):
        if self.path:
            Path(self.path).write_text("ran", encoding="utf-8")
        return {"value": "marker"}


class Saboteur(Component):
    """把日志目录换成一个同名文件：此后任何写进该目录的尝试都会失败。"""

    name = "Saboteur"
    title = "破坏日志目录"

    @staticmethod
    def config_schema():
        return {"path": {"type": "string", "default": ""}}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        self.path = config["path"]

    def invoke(self):
        target = Path(self.path)
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        target.write_text("blocked", encoding="utf-8")
        return {"value": "sabotaged"}


class BoomInit(Component):
    name = "BoomInit"
    title = "初始化就炸"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        raise RuntimeError("BOOM-INIT 初始化就炸了")

    def invoke(self):
        return {"value": "unreachable"}


class Boom(Component):
    name = "Boom"
    title = "必炸"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        pass

    def invoke(self):
        raise RuntimeError("BOOM-SENTINEL 节点炸了")


class Wide(Component):
    """600 个输出端口，每个 600 字符：整条记录远超 256 KiB，用来打二级降级。"""

    name = "Wide"
    title = "多端口"

    PORTS = 600

    @staticmethod
    def config_schema():
        return {"chars": {"type": "integer", "default": 600}}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {f"p{index}": {"type": "num"} for index in range(Wide.PORTS)}

    def __init__(self, config):
        self.chars = config["chars"]

    def invoke(self):
        return {f"p{index}": "W" * self.chars for index in range(Wide.PORTS)}


class HugeBoom(Component):
    """失败原因本身就有 300 KB：换掉 output 预览也压不到 256 KiB 以内，用来打三级降级。"""

    name = "HugeBoom"
    title = "巨型错误"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"value": {"type": "num"}}

    def __init__(self, config):
        pass

    def invoke(self):
        raise RuntimeError("E" * 300000)


COMPONENTS = [Echo, Chain, LongText, Marker, Saboteur, Boom, BoomInit, Wide, HugeBoom]
'''

_TEMP_DIR = None
_REGISTRY = None


def get_registry():
    global _TEMP_DIR, _REGISTRY
    if _REGISTRY is None:
        _TEMP_DIR = tempfile.TemporaryDirectory(prefix="engine_run_log_")
        write_plugin(
            _TEMP_DIR.name,
            "rlg",
            {
                "__init__.py": "",
                "components.py": _PLUGIN_SOURCE,
                "types.py": 'TYPES = {"num": "数字"}\n',
            },
        )
        _REGISTRY = Registry().load(_TEMP_DIR.name)
    return _REGISTRY


def cleanup():
    global _TEMP_DIR, _REGISTRY
    if _TEMP_DIR is not None:
        root = str(Path(_TEMP_DIR.name).resolve())
        while root in sys.path:
            sys.path.remove(root)
        for name in [n for n in sys.modules if n == "rlg" or n.startswith("rlg.")]:
            del sys.modules[name]
        _TEMP_DIR.cleanup()
        _TEMP_DIR = None
    _REGISTRY = None


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

def _flow(nodes, env=None, name="run_log_case"):
    raw = {"name": name, "nodes": nodes}
    if env is not None:
        raw["env"] = env
    return raw


def _write(work, raw, name="flow.json"):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    path = work / name
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return path


def _case_dir(tmp):
    """工作流放 work/，日志放 logs/：rglob("*.json") 才不会把 flow.json 算进来。"""
    work = Path(tmp) / "work"
    logs = Path(tmp) / "logs"
    work.mkdir(parents=True, exist_ok=True)
    return work, logs


def _execute(tmp, nodes, *, cli_env=None, env=None):
    work, logs = _case_dir(tmp)
    variables = {"run_log_dir": str(logs)}
    variables.update(cli_env or {})
    path = _write(work, _flow(nodes, env))
    execution = execute(get_registry(), str(path), cli_env=variables, hook=hook_path())
    return execution, logs, path


def _files(log_dir):
    directory = Path(log_dir)
    if not directory.is_dir():
        return []
    return sorted(entry.name for entry in directory.iterdir() if entry.is_file())


def _records(log_dir):
    """文件名（去扩展名）-> 记录对象。目录不存在返回空字典。"""
    directory = Path(log_dir)
    found = {}
    if not directory.is_dir():
        return found
    for entry in sorted(directory.iterdir()):
        if not entry.is_file() or entry.suffix != ".json":
            continue
        found[entry.stem] = json.loads(entry.read_text(encoding="utf-8"))
    return found


def _terminal_nodes(raw, order):
    """出度为 0 的节点，按拓扑序。直接从连线算，不抄实现的写法。"""
    used = {
        spec["from"]
        for item in raw["nodes"]
        for spec in (item.get("inputs") or {}).values()
    }
    return [node_id for node_id in order if node_id not in used]


def _one_record(logs, label="本轮"):
    files = _files(logs)
    check(len(files) == 1, f"{label}应恰好写一个记录文件，实际 {len(files)} 个：{files}")
    record = json.loads((Path(logs) / files[0]).read_text(encoding="utf-8"))
    check(
        files[0] == f"{record['run_id']}.json",
        f"文件名应是 <run_id>.json（契约：<run_log_dir>/<run_id>.json），"
        f"实际 {files[0]!r} / run_id={record['run_id']!r}",
    )
    return record, Path(logs) / files[0]


# ---------------------------------------------------------------------------
# §10 字段与类型
# ---------------------------------------------------------------------------

def case_record_shape():
    """跑一个最小工作流：一个 <run_id>.json、§10 字段齐全、类型与取值自洽。"""
    with tempfile.TemporaryDirectory(prefix="run_log_shape_") as tmp, env_guard():
        nodes = [node("n1", "rlg", "Echo", {"tag": "日报"})]
        work, logs = _case_dir(tmp)
        path = _write(work, _flow(nodes))
        execution = execute(
            get_registry(),
            str(path),
            cli_env={
                "run_log_dir": str(logs),
                "run_log_label": "日报生成",
                "run_log_source": str(path),
            },
            hook=hook_path(),
        )
        record, file_path = _one_record(logs)

        check(
            set(record) == RECORD_KEYS,
            f"§10 字段集合应恰好是 {sorted(RECORD_KEYS)}，"
            f"多出 {sorted(set(record) - RECORD_KEYS)}、缺少 {sorted(RECORD_KEYS - set(record))}",
        )
        check(
            record["v"] == 1 and not isinstance(record["v"], bool),
            f"v 应是 int 1，实际 {record['v']!r}",
        )
        check(
            record["status"] in ("ok", "failed"),
            f"status 只能是 ok/failed，实际 {record['status']!r}",
        )
        check(record["status"] == "ok", f"这轮应成功，记录却是 {record['status']!r}")
        check(
            record["run_id"] == execution.run_id,
            f"run_id 应取自 Execution.run_id：{record['run_id']!r} != {execution.run_id!r}",
        )
        check(
            RUN_ID_RE.fullmatch(record["run_id"]) is not None,
            f"run_id 形状不对：{record['run_id']!r}",
        )
        check(isinstance(record["started_at"], str), "started_at 应是字符串")
        started = datetime.fromisoformat(record["started_at"])
        check(
            started.tzinfo is not None and started.utcoffset() is not None,
            f"started_at 必须带时区，实际 {record['started_at']!r}",
        )
        check(
            started == execution.started_at,
            f"started_at 应取自 Execution.started_at："
            f"{record['started_at']!r} != {execution.started_at.isoformat()!r}",
        )
        check(
            isinstance(record["duration_ms"], float),
            f"duration_ms 应是 float，实际 {type(record['duration_ms']).__name__}",
        )
        check(record["duration_ms"] > 0, f"duration_ms 应是正数，实际 {record['duration_ms']!r}")
        check(
            record["duration_ms"] <= execution.duration_ms,
            f"钩子自测耗时（serve 内计）不该超过引擎整轮耗时："
            f"{record['duration_ms']} > {execution.duration_ms}",
        )
        check(record["label"] == "日报生成", f"label 应来自 run_log_label：{record['label']!r}")
        check(
            record["source"] == str(path),
            f"source 应来自 run_log_source：{record['source']!r}",
        )
        check(isinstance(record["input"], dict) and set(record["input"]) == {"env"},
              f"input 只应有 env 一个键，实际 {sorted(record['input'])}")
        check(isinstance(record["input"]["env"], dict), "input.env 应是对象")
        check(record["errors"] == {}, f"成功运行 errors 应为空对象，实际 {record['errors']!r}")
        check(record["error"] is None, f"成功运行 error 应为 null，实际 {record['error']!r}")
        check(record["truncated"] is False, f"未截断时 truncated 应为 false：{record['truncated']!r}")
        check(
            list(record["output"]) == ["n1"],
            f"最小图只有一个末端节点 n1，output 应为 {{'n1': ...}}，实际 {list(record['output'])}",
        )
        check(
            record["output"]["n1"] == {"value": preview_mod.preview("日报")},
            f"output.n1 应是 port→preview，实际 {record['output']['n1']!r}",
        )
        text = file_path.read_text(encoding="utf-8")
        check(text.count("\n") <= 1, f"一个文件应装一个 JSON 对象，实际多行：{text[:200]!r}")


def case_labels_default_null():
    """不给 run_log_label / run_log_source 时，两键写 null（不是空串、不是缺键）。"""
    with tempfile.TemporaryDirectory(prefix="run_log_nulls_") as tmp, env_guard():
        execution, logs, _ = _execute(
            tmp, [node("n1", "rlg", "Echo", {"tag": "v1"})]
        )
        record, _ = _one_record(logs)
        check(record["label"] is None, f"没设 run_log_label 时 label 应为 null：{record['label']!r}")
        check(record["source"] is None, f"没设 run_log_source 时 source 应为 null：{record['source']!r}")


def case_output_only_terminal_nodes():
    """三节点：链 n1→n2 加分支 n1→n3，output 只含出度为 0 的 n2/n3，按拓扑序。"""
    with tempfile.TemporaryDirectory(prefix="run_log_terminal_") as tmp, env_guard():
        nodes = [
            node("n1", "rlg", "Echo", {"tag": "v1"}),
            node("n2", "rlg", "Chain", {"tag": "c2"}, {"value": {"from": "n1", "port": "value"}}),
            node("n3", "rlg", "Chain", {"tag": "c3"}, {"value": {"from": "n1", "port": "value"}}),
        ]
        raw = _flow(nodes)
        work, logs = _case_dir(tmp)
        path = _write(work, raw)
        execution = execute(
            get_registry(), str(path), cli_env={"run_log_dir": str(logs)}, hook=hook_path()
        )
        report = validate(get_registry(), raw)
        check(report.ok, f"夹具工作流应校验通过：{report.errors}")
        expected = _terminal_nodes(raw, report.workflow.order)
        check(sorted(expected) == ["n2", "n3"], f"夹具的末端节点应是 n2/n3：{expected}")

        record, _ = _one_record(logs)
        check(
            list(record["output"]) == expected,
            f"output 应是末端节点且按拓扑序 {expected}，实际 {list(record['output'])}",
        )
        check(
            "n1" not in record["output"],
            f"中间节点 n1 不该进 output（节点级日志不做）：{list(record['output'])}",
        )
        check(
            record["output"]["n2"] == {"value": preview_mod.preview("v1->c2")},
            f"output.n2 预览不对：{record['output']['n2']!r}",
        )
        check(
            record["output"]["n3"] == {"value": preview_mod.preview("v1->c3")},
            f"output.n3 预览不对：{record['output']['n3']!r}",
        )
        check(
            execution.status == {"n1": "fresh", "n2": "fresh", "n3": "fresh"},
            f"夹具应全部跑完：{execution.status}",
        )


def case_env_redacted():
    """input.env 按 §10 键名脱敏：命中即 "<redacted>"，不命中原样；大小写混写也命中。"""
    with tempfile.TemporaryDirectory(prefix="run_log_redact_") as tmp, env_guard():
        sentinels = {
            "api_token": "tok-SENTINEL-A",
            "secret": "sec-SENTINEL-B",
            "DB_PASSWORD": "pwd-SENTINEL-C",
            "SERVICE_CREDENTIAL": "cred-SENTINEL-D",
            "access_key": "ak-SENTINEL-E",
        }
        flow_env = {
            "API_KEY": "key-SENTINEL-F",
            "Token": "tok-SENTINEL-G",
            "MODE": "from-flow",
        }
        execution, logs, _ = _execute(
            tmp,
            [node("n1", "rlg", "Echo", {"tag": "v1"})],
            env=flow_env,
            cli_env={**sentinels, "MODE": "daily"},
        )
        record, file_path = _one_record(logs)
        env = record["input"]["env"]

        for key in list(sentinels) + list(flow_env):
            if key.lower() in ("mode",):
                continue
            check(
                key in env,
                f"脱敏是替换值、不是删键：input.env 里应保留 {key!r}，实际 {sorted(env)}",
            )
            check(
                env[key] == REDACTED,
                f"{key!r} 的值应被替换成 {REDACTED!r}，实际 {env[key]!r}",
            )
        check(
            env.get("MODE") == "daily",
            f"键名不命中脱敏的 MODE 应保留原值，且 -e 覆盖工作流 env（应为 daily）："
            f"{env.get('MODE')!r}",
        )
        text = file_path.read_text(encoding="utf-8")
        for value in list(sentinels.values()) + list(flow_env.values()):
            check(
                value not in text,
                f"原值 {value!r} 不该出现在记录文件的任何位置（§10 脱敏）",
            )
        # 夹具自检：要脱敏的键命中契约正则，不该脱敏的 MODE 不命中（否则这条用例测错了地方）
        for key in list(sentinels) + ["API_KEY", "Token"]:
            check(
                SECRET_RE.search(key) is not None,
                f"夹具键 {key!r} 按 §10 正则不该命中，说明用例构造错了",
            )
        check(
            SECRET_RE.search("MODE") is None,
            "MODE 不该命中脱敏正则，否则「保留原值」这半条断言无意义",
        )


def case_truncation_custom_limit():
    """run_log_max_chars 调小后：预览截断、末尾有 …(截断)、truncated=true。"""
    with tempfile.TemporaryDirectory(prefix="run_log_trunc_") as tmp, env_guard():
        nodes = [node("n1", "rlg", "LongText", {"chars": 100})]
        execution, logs, _ = _execute(tmp, nodes, cli_env={"run_log_max_chars": "20"})
        record, _ = _one_record(logs)
        text = record["output"]["n1"]["text"]
        full = preview_mod.preview("A" * 100)
        check(
            text.endswith(TRUNC_MARK),
            f"截断后预览末尾应有 {TRUNC_MARK!r}，实际 {text[-12:]!r}",
        )
        kept = text[: -len(TRUNC_MARK)]
        check(
            len(kept) <= 20,
            f"截断后保留的正文应不超过 run_log_max_chars=20，实际 {len(kept)} 字符",
        )
        check(
            full.startswith(kept),
            f"截断应是原预览的前缀（不能换行/重排）：kept={kept[:20]!r} full={full[:20]!r}",
        )
        check(
            record["truncated"] is True,
            f"截断过就应 truncated=true，实际 {record['truncated']!r}",
        )


def case_record_too_big_uses_placeholder():
    """§10 二级降级：整条超 256 KiB → output 预览换成「<过长，已省略>」，端口名保留、truncated=true。"""
    with tempfile.TemporaryDirectory(prefix="run_log_wide_") as tmp, env_guard():
        execution, logs, _ = _execute(tmp, [node("n1", "rlg", "Wide", {"chars": 600})])
        record, file_path = _one_record(logs)
        ports = record["output"].get("n1") or {}
        expected = {f"p{index}" for index in range(600)}
        check(
            set(ports) == expected,
            f"降级只换预览正文、端口名要保留：应有 {len(expected)} 个端口，"
            f"实际 {len(ports)} 个（缺 {sorted(expected - set(ports))[:3]}）",
        )
        check(
            set(ports.values()) == {OMIT_MARK},
            f"输出预览正文应换成 {OMIT_MARK!r}，实际样本 {list(ports.values())[:2]!r}",
        )
        check(
            record["truncated"] is True,
            f"降级过就应 truncated=true，实际 {record['truncated']!r}",
        )
        size = len(file_path.read_bytes())
        check(
            size <= RECORD_LIMIT,
            f"降级后整条记录应回到 256 KiB（{RECORD_LIMIT} 字节）以内，实际 {size} 字节",
        )
        check(
            600 * 602 > RECORD_LIMIT,
            "夹具没撑过 256 KiB（600 端口 × 600 字符），这条用例测不到降级分支",
        )
        check(
            execution.status == {"n1": "fresh"},
            f"降级只影响记录，不影响运行：{execution.status}",
        )


def case_record_still_too_big_writes_nothing():
    """§10 三级降级：换占位仍超 256 KiB → 整条不写、stderr 一行警告、运行结果不受影响。"""
    with tempfile.TemporaryDirectory(prefix="run_log_toobig_") as tmp, env_guard():
        hook = hook_path()
        work, logs = _case_dir(tmp)
        path = _write(work, _flow([node("n1", "rlg", "HugeBoom")]))
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            exc = expect_raises(
                ExecutionError,
                lambda: execute(
                    get_registry(),
                    str(path),
                    cli_env={"run_log_dir": str(logs)},
                    hook=hook,
                ),
            )
        check(
            len(str(exc)) > RECORD_LIMIT,
            f"夹具要让 errors/error 自己就撑过 256 KiB（换占位也压不下来），"
            f"实际 {len(str(exc))} 字符",
        )
        check(
            "E" * 1000 in str(exc),
            "§9.8 硬约束 1：运行期异常必须原样上抛，钩子不能为了写记录截断它",
        )
        check(
            _files(logs) == [],
            f"§10：换占位仍超 256 KiB 时整条不写，实际写了 {_files(logs)}",
        )
        check(
            buffer.getvalue().strip() != "",
            "§10：放弃记录时必须往 stderr 打一行警告，实际 stderr 是空的",
        )


def case_hook_config_keys_excluded():
    """§9.8：钩子自己的配置键不进记录（input.env 里该剔掉），别的 -e 值照旧入档。"""
    with tempfile.TemporaryDirectory(prefix="run_log_cfg_") as tmp, env_guard():
        execution, logs, _ = _execute(
            tmp,
            [node("n1", "rlg", "Echo", {"tag": "v1"})],
            cli_env={
                "run_log_label": "日报生成",
                "run_log_source": "flow.json",
                "run_log_max_chars": "80",
                "MODE": "daily",
            },
        )
        record, _ = _one_record(logs)
        env = record["input"]["env"]
        for key in HOOK_CONFIG_KEYS:
            check(
                key not in env,
                f"§9.8：钩子配置键 {key!r} 不该进记录的 input.env（实际 keys={sorted(env)}）",
            )
        check(
            env.get("MODE") == "daily",
            f"剔除只针对钩子自己的键，别的 -e 值照旧入档：MODE={env.get('MODE')!r}",
        )
        check(
            record["label"] == "日报生成" and record["source"] == "flow.json",
            f"被剔掉的键只影响 input.env，label/source 仍要写进去："
            f"{record['label']!r} / {record['source']!r}",
        )


def case_preview_unchanged_when_short():
    """没超上限时：truncated=false，预览与 iceengine.preview.preview() 逐字一致。"""
    with tempfile.TemporaryDirectory(prefix="run_log_short_") as tmp, env_guard():
        execution, logs, _ = _execute(
            tmp, [node("n1", "rlg", "LongText", {"chars": 10})]
        )
        record, _ = _one_record(logs)
        check(
            record["truncated"] is False,
            f"没超上限时 truncated 应为 false，实际 {record['truncated']!r}",
        )
        check(
            record["output"]["n1"]["text"] == preview_mod.preview("A" * 10),
            f"预览应与 result_file 同口径（preview()）："
            f"{record['output']['n1']['text']!r}",
        )


def case_failed_run_recorded():
    """必失败的图：记录照写、status=failed、errors 按节点 id、error 是整轮原因，异常原样上抛。"""
    with tempfile.TemporaryDirectory(prefix="run_log_failed_") as tmp, env_guard():
        hook = hook_path()
        nodes = [node("n1", "rlg", "Boom")]
        work, logs = _case_dir(tmp)
        path = _write(work, _flow(nodes))
        exc = expect_raises(
            ExecutionError,
            lambda: execute(
                get_registry(),
                str(path),
                cli_env={"run_log_dir": str(logs)},
                hook=hook,
            ),
        )
        check(
            "BOOM-SENTINEL" in str(exc),
            f"§9.8 硬约束 1：运行期异常必须原样上抛（不是 HookError），实际 {str(exc)!r}",
        )
        check(
            getattr(exc, "node_id", None) == "n1",
            f"上抛的 ExecutionError 应带 node_id=n1，实际 {getattr(exc, 'node_id', None)!r}",
        )
        record, _ = _one_record(logs, "失败的一轮")
        check(record["status"] == "failed", f"有节点报错时 status 应是 failed：{record['status']!r}")
        check(
            set(record["errors"]) == {"n1"},
            f"errors 应是「节点 id → 失败原因」，键实际 {sorted(record['errors'])}",
        )
        check(
            "BOOM-SENTINEL" in str(record["errors"]["n1"]),
            f"errors.n1 应带该节点的失败原因：{record['errors']['n1']!r}",
        )
        check(
            isinstance(record["error"], str) and "BOOM-SENTINEL" in record["error"],
            f"error 应是整轮被异常打断的原因（非 null 字符串）：{record['error']!r}",
        )
        check(
            isinstance(record["errors"], dict) and isinstance(record["error"], str),
            f"§10 语义区分：errors 是节点 id→原因的对象、error 是本轮原因（str|null）；"
            f"实际 errors={type(record['errors']).__name__}、"
            f"error={type(record['error']).__name__}",
        )
        check(
            record["output"] == {},
            f"失败的一轮里末端节点 n1 没有结果，output 应为空对象：{record['output']!r}",
        )
        check(record["v"] == 1 and RUN_ID_RE.fullmatch(record["run_id"]) is not None,
              f"失败的一轮同样要写完整记录：{record}")


def case_hook_never_raises():
    """写记录失败（日志目录被换成同名文件）只打 stderr 警告，运行结果与 run_id 不受影响。"""
    with tempfile.TemporaryDirectory(prefix="run_log_sabotage_") as tmp, env_guard():
        logs = Path(tmp) / "logs"
        nodes = [
            node("n1", "rlg", "Saboteur", {"path": str(logs)}),
            node("n2", "rlg", "Echo", {"tag": "after"}),
        ]
        raw = _flow(nodes)
        work = Path(tmp) / "work"
        path = _write(work, raw)
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            execution = execute(
                get_registry(),
                str(path),
                cli_env={"run_log_dir": str(logs)},
                hook=hook_path(),
            )
        check(
            logs.is_file(),
            f"夹具应把日志目录换成一个文件（否则这条用例没测到写失败）：{logs}",
        )
        check(
            RUN_ID_RE.fullmatch(execution.run_id or "") is not None,
            f"运行本身要照常完成：run_id={execution.run_id!r}",
        )
        check(
            execution.status == {"n1": "fresh", "n2": "fresh"},
            f"§9.8 硬约束 1：写记录失败不能中止运行，实际状态 {execution.status}",
        )
        check(execution.errors == {}, f"写记录失败不该污染 execution.errors：{execution.errors}")
        baseline = run_without_hook(validate(get_registry(), raw).workflow, get_registry())
        for node_id in ("n1", "n2"):
            check(
                execution.results[node_id].outputs == baseline[node_id].outputs,
                f"§9.8 硬约束 2：挂上写失败的钩子后 {node_id} 输出变了："
                f"{execution.results[node_id].outputs!r} != {baseline[node_id].outputs!r}",
            )
        warning = buffer.getvalue().strip()
        check(
            warning != "",
            "§9.8 硬约束 1：放弃本次记录时必须往 stderr 打一行警告，实际 stderr 是空的",
        )
        check(
            not (logs / f"{execution.run_id}.json").exists(),
            f"日志目录已被破坏，不该凭空出现 {execution.run_id}.json",
        )


class _NoRunIdExecution:
    """没有 run_id 的一轮：serve() 只碰 run_all()，记录要用的字段就这几个。"""

    def __init__(self, run_id):
        self.run_id = run_id
        self.status = {}
        self.results = {}
        self.errors = {}
        self.started_at = datetime.now().astimezone()
        self.label = None
        self.source = None

    def run_all(self):
        return None


def case_missing_run_id_writes_nothing():
    """没有 run_id 的一轮：一行 [run_log] 警告、不落文件、不外抛；有 run_id 照写。"""
    for missing in (None, ""):
        with tempfile.TemporaryDirectory(prefix="run_log_no_run_id_") as tmp, env_guard():
            logs = Path(tmp) / "logs"
            os.environ["run_log_dir"] = str(logs)
            context = hooks_mod.load(hook_path())
            check(context.serve is not None, "钩子必须定义 serve(execution)（§9.8）")
            buffer = io.StringIO()
            try:
                with redirect_stderr(buffer):
                    context.serve(_NoRunIdExecution(missing))
            except BaseException as exc:
                check(
                    False,
                    f"run_id={missing!r} 时写记录不许外抛（§9.8 硬约束 1），"
                    f"实际抛了 {type(exc).__name__}：{exc}",
                )
            check(
                _files(logs) == [],
                f"run_id={missing!r} 没有文件名可用，不该落任何记录，实际 {_files(logs)}",
            )
            stderr_text = buffer.getvalue()
            check(
                "[run_log]" in stderr_text,
                f"run_id={missing!r} 必须在 stderr 打一行 [run_log] 警告，"
                f"实际 {stderr_text!r}",
            )
            check(
                "run_id" in stderr_text,
                f"警告要说清是因为没有 run_id，实际 {stderr_text!r}",
            )

    # 正常路径：有 run_id 时必须照写 <run_id>.json，别把正常写路径一起砍掉
    with tempfile.TemporaryDirectory(prefix="run_log_with_run_id_") as tmp, env_guard():
        execution, logs, _ = _execute(tmp, [node("n1", "rlg", "Echo", {"tag": "v1"})])
        check(
            RUN_ID_RE.fullmatch(execution.run_id or "") is not None,
            f"真跑的 run_id 应合 §10 格式：{execution.run_id!r}",
        )
        check(
            (logs / f"{execution.run_id}.json").is_file(),
            f"有 run_id 时照写 <run_id>.json，实际目录里是 {_files(logs)}",
        )


def case_install_requires_run_log_dir():
    """没设 run_log_dir：install 阶段就 HookError，一次运行都没发生。"""
    with tempfile.TemporaryDirectory(prefix="run_log_install_missing_") as tmp, env_guard():
        hook = hook_path()
        marker = Path(tmp) / "ran.txt"
        work, logs = _case_dir(tmp)
        path = _write(work, _flow([node("n1", "rlg", "Marker", {"path": str(marker)})]))
        exc = expect_raises(
            HookError,
            lambda: execute(get_registry(), str(path), cli_env={}, hook=hook),
        )
        check(
            "run_log_dir" in str(exc),
            f"install 报错应点名 run_log_dir：{str(exc)!r}",
        )
        check(
            not marker.exists(),
            f"§9.8：配置错在 install 阶段就报错退出、不开跑，实际节点已执行（{marker} 存在）",
        )


def case_install_rejects_unwritable_dir():
    """run_log_dir 建不出来（父路径被同名文件占住）：install 阶段报错，一次运行都没发生。"""
    with tempfile.TemporaryDirectory(prefix="run_log_install_blocked_") as tmp, env_guard():
        hook = hook_path()
        blocked = Path(tmp) / "blocked"
        blocked.write_text("i am a file", encoding="utf-8")
        marker = Path(tmp) / "ran.txt"
        work, _ = _case_dir(tmp)
        path = _write(work, _flow([node("n1", "rlg", "Marker", {"path": str(marker)})]))
        expect_raises(
            HookError,
            lambda: execute(
                get_registry(),
                str(path),
                cli_env={"run_log_dir": str(blocked / "runs")},
                hook=hook,
            ),
        )
        check(
            not marker.exists(),
            "§9.8：install 阶段报错后不许开跑，实际节点已执行",
        )


def case_install_rejects_dir_that_is_a_file():
    """run_log_dir 指向一个已存在的普通文件：install 阶段报错，不开跑。"""
    with tempfile.TemporaryDirectory(prefix="run_log_install_file_") as tmp, env_guard():
        hook = hook_path()
        as_file = Path(tmp) / "logs.json"
        as_file.write_text("not a dir", encoding="utf-8")
        marker = Path(tmp) / "ran.txt"
        work, _ = _case_dir(tmp)
        path = _write(work, _flow([node("n1", "rlg", "Marker", {"path": str(marker)})]))
        expect_raises(
            HookError,
            lambda: execute(
                get_registry(),
                str(path),
                cli_env={"run_log_dir": str(as_file)},
                hook=hook,
            ),
        )
        check(not marker.exists(), "§9.8：install 阶段报错后不许开跑，实际节点已执行")


def case_two_runs_two_files():
    """prepare 一次、run_once 两次（平台走的路子）：两个文件、各自完整、互不覆盖。"""
    with tempfile.TemporaryDirectory(prefix="run_log_tworuns_") as tmp, env_guard():
        work, logs = _case_dir(tmp)
        path = _write(work, _flow([node("n1", "rlg", "Echo", {"tag": "v1"})]))
        execution = prepare(
            get_registry(),
            str(path),
            cli_env={"run_log_dir": str(logs)},
            hook_path=hook_path(),
        )
        try:
            run_once(execution)
            first_id = execution.run_id
            first_text = (logs / f"{first_id}.json").read_text(encoding="utf-8")
            run_once(execution)
            second_id = execution.run_id
        finally:
            execution.close()
        check(first_id != second_id, f"run_once 每轮换 run_id：{first_id!r} == {second_id!r}")
        files = _files(logs)
        check(
            files == sorted([f"{first_id}.json", f"{second_id}.json"]),
            f"两轮应是两个 <run_id>.json（一次运行一个文件、不追加、不重写别人）："
            f"实际 {files}",
        )
        check(
            (logs / f"{first_id}.json").read_text(encoding="utf-8") == first_text,
            "第二轮不能改动第一轮的记录文件",
        )
        for run_id in (first_id, second_id):
            record = json.loads((logs / f"{run_id}.json").read_text(encoding="utf-8"))
            check(record["run_id"] == run_id, f"{run_id}.json 里的 run_id 对不上：{record['run_id']!r}")
            check(record["v"] == 1, f"{run_id}.json 的 v 应是 1：{record['v']!r}")
            check(record["status"] == "ok", f"{run_id}.json 应是成功记录：{record['status']!r}")


def case_no_temp_files_left():
    """原子写不许留残渣：目录里除了 <run_id>.json 不该有临时文件。"""
    with tempfile.TemporaryDirectory(prefix="run_log_atomic_") as tmp, env_guard():
        execution, logs, _ = _execute(tmp, [node("n1", "rlg", "Echo", {"tag": "v1"})])
        files = _files(logs)
        check(files == [f"{execution.run_id}.json"], f"目录里应只剩记录文件，实际 {files}")


# 顶层模块名 → 命中时的原因（§9.8 / §10）
READER_MODULES = {
    "wfplatform": "§10 写者不许 import 读取方",
    "studio": "§9.8 写者不许为了复用脱敏去 import 别的模块",
}


def _forbidden_imports(source):
    """按 AST 找出真实 import 里命中的读取方模块，返回 [(行号, 模块名, 原因)]。

    只认 ``import x`` / ``from x import …`` 的绝对导入：``from . import x`` 这类包内
    相对导入不可能落到别的顶层模块，跳过。文档字符串、注释、字符串字面量里提到模块名
    （例如讲多进程时写 ``python -m wfplatform run``）不是 import，不能算违规。
    """
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.lineno, node.module)] if node.level == 0 and node.module else []
        else:
            continue
        for lineno, module in names:
            reason = READER_MODULES.get(module.split(".", 1)[0])
            if reason:
                hits.append((lineno, module, reason))
    return hits


def case_hook_does_not_import_reader():
    """§9.8/§10：写者不 import 读取方（platform），脱敏也不许借别人的模块。"""
    path = Path(hook_path())
    texts = []
    for entry in sorted(path.rglob("*.py")):
        texts.append((entry.relative_to(path).as_posix(), entry.read_text(encoding="utf-8")))
    check(texts, "钩子目录里应至少有一个 .py")
    for name, text in texts:
        hits = _forbidden_imports(text)
        check(
            not hits,
            f"{name} 导入了读取方模块："
            + "；".join(
                f"第 {lineno} 行 import {module!r}（{reason}）" for lineno, module, reason in hits
            ),
        )


def case_validation_failure_writes_no_record():
    """v1 边界（§10）：校验阶段就失败的一轮不产生记录，错误照常上抛。"""
    with tempfile.TemporaryDirectory(prefix="run_log_badflow_") as tmp, env_guard():
        hook = hook_path()
        work, logs = _case_dir(tmp)
        nodes = [
            {
                "id": "n1",
                "plugin": "不存在的插件",
                "component": "Missing",
                "config": {},
                "inputs": {},
            }
        ]
        path = _write(work, _flow(nodes))
        expect_raises(
            ValidationFailed,
            lambda: execute(
                get_registry(),
                str(path),
                cli_env={"run_log_dir": str(logs)},
                hook=hook,
            ),
        )
        check(
            _files(logs) == [],
            f"§10 v1：校验阶段失败不产生记录，实际写了 {_files(logs)}",
        )


def case_init_failure_writes_no_record():
    """v1 边界（§10）：节点实例化就失败的一轮不产生记录，错误照常上抛。"""
    with tempfile.TemporaryDirectory(prefix="run_log_badinit_") as tmp, env_guard():
        hook = hook_path()
        work, logs = _case_dir(tmp)
        path = _write(work, _flow([node("n1", "rlg", "BoomInit")]))
        exc = expect_raises(
            ExecutionError,
            lambda: execute(
                get_registry(),
                str(path),
                cli_env={"run_log_dir": str(logs)},
                hook=hook,
            ),
        )
        check(
            "BOOM-INIT" in str(exc),
            f"初始化失败的原文应原样上抛：{str(exc)!r}",
        )
        check(
            _files(logs) == [],
            f"§10 v1：初始化阶段失败不产生记录，实际写了 {_files(logs)}",
        )


CASES = [
    ("记录形状：一个 <run_id>.json、§10 字段/类型/取值自洽", case_record_shape),
    ("label / source 缺省写 null", case_labels_default_null),
    ("output 只含出度为 0 的末端节点，按拓扑序", case_output_only_terminal_nodes),
    ("input.env 按 §10 键名脱敏（大小写混写也命中）", case_env_redacted),
    ("run_log_max_chars 调小：预览截断 + …(截断) + truncated=true", case_truncation_custom_limit),
    ("没超上限：truncated=false 且预览与 preview() 一致", case_preview_unchanged_when_short),
    ("整条超 256 KiB：预览换「<过长，已省略>」、端口名保留、truncated=true", case_record_too_big_uses_placeholder),
    ("换占位仍超 256 KiB：整条不写 + stderr 警告，运行不受影响", case_record_still_too_big_writes_nothing),
    ("钩子配置键不进 input.env", case_hook_config_keys_excluded),
    ("失败的一轮：记录照写、errors 按节点 id、error 是整轮原因", case_failed_run_recorded),
    ("写记录失败只打警告：运行结果与 run_id 不受影响", case_hook_never_raises),
    ("没有 run_id：一行警告、不落文件、不外抛", case_missing_run_id_writes_nothing),
    ("install：缺 run_log_dir 启动即报错且不开跑", case_install_requires_run_log_dir),
    ("install：目录建不出来启动即报错且不开跑", case_install_rejects_unwritable_dir),
    ("install：run_log_dir 是普通文件时启动即报错", case_install_rejects_dir_that_is_a_file),
    ("prepare + run_once 两轮：两个文件、各自完整、互不覆盖", case_two_runs_two_files),
    ("原子写不留临时文件", case_no_temp_files_left),
    ("写者不 import 读取方（platform / studio）", case_hook_does_not_import_reader),
    ("校验阶段失败不产生记录（v1 边界）", case_validation_failure_writes_no_record),
    ("初始化阶段失败不产生记录（v1 边界）", case_init_failure_writes_no_record),
]


def main():
    try:
        return run_cases("run_log", CASES)
    finally:
        cleanup()


if __name__ == "__main__":
    sys.exit(main())
