"""flow 操作：get / put / validate / run。

    python scripts/flow.py get      --project AbCdEf --path flows/demo.flow
    python scripts/flow.py put      --project AbCdEf --path flows/demo.flow --from demo.flow
    python scripts/flow.py validate --project AbCdEf flows/demo.flow
    python scripts/flow.py run      --project AbCdEf flows/demo.flow

TARGET 只接受**项目内相对路径**；本地文件只能经 ``--from`` / stdin 上传，不能直接当 TARGET。
run 前先做 5 秒健康检查，执行请求默认不限超时（长工作流是正常用法），可用 --timeout 设客户端上限。
stdout 只输出 JSON（get 原样输出 flow 文本、-h 输出帮助，两者例外）。
退出码：0 成功、1 失败、2 参数错误。
"""

import argparse
import json
import math
import sys

from _client import (
    CliError,
    JsonArgumentParser,
    UsageError,
    add_launcher,
    add_project,
    entry,
    http_call,
    http_call_raw,
    project_base,
    quote_path,
    read_local_text,
    resolve_workflow,
)


def cmd_get(args):
    payload = http_call(project_base(args), "GET", "/api/file?path=" + quote_path(args.path))
    if payload.get("kind") != "text" or payload.get("text") is None:
        raise CliError([f"{args.path} 不是文本文件（kind={payload.get('kind')}）"], status=200)
    # 原文逐字节输出：文本模式的换行翻译会改写 \r\n，必须写 buffer
    sys.stdout.buffer.write(payload["text"].encode("utf-8"))
    sys.stdout.buffer.flush()
    return None


def _put_source(args):
    given = [args.from_path is not None, args.stdin]
    if sum(given) != 1:
        raise UsageError(["put 需要 --from 或 -（读 stdin）二选一"])
    if args.from_path is not None:
        return read_local_text(args.from_path)
    try:
        return sys.stdin.buffer.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UsageError([f"stdin 不是 UTF-8：{exc}"]) from None


def cmd_put(args):
    base = project_base(args)
    text = _put_source(args)
    if not args.force:
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            raise CliError([f"不是合法 JSON：{exc}"]) from None
    return http_call(base, "POST", "/api/file", {"path": args.path, "text": text})


def _workflow_of(text):
    try:
        workflow = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliError([f"TARGET 不是合法 JSON：{exc}"]) from None
    if not isinstance(workflow, dict):
        raise CliError(["TARGET 顶层必须是 JSON 对象"])
    return workflow


def cmd_validate(args):
    base = project_base(args)
    workflow = _workflow_of(resolve_workflow(base, args.target))
    return http_call_raw(base, "POST", "/api/validate", {"workflow": workflow})


def cmd_run(args):
    base = project_base(args)
    workflow = _workflow_of(resolve_workflow(base, args.target))
    return http_call_raw(base, "POST", "/api/run", {"workflow": workflow}, timeout=args.timeout)


def _seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0 or seconds >= 1e9:
        raise argparse.ArgumentTypeError("必须是大于 0 且小于 1e9 的有限秒数")
    return seconds


def build_parser():
    parser = JsonArgumentParser(prog="flow.py", description="workflow-studio flow 操作")
    add_launcher(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    child = sub.add_parser("get", help="原样输出项目内 flow 文本", description="原样输出项目内 flow 文本")
    add_launcher(child)
    add_project(child)
    child.add_argument("--path", required=True, help="项目内相对路径")
    child.set_defaults(func=cmd_get)

    child = sub.add_parser("put", help="校验 JSON 后整文件写 flow", description="校验 JSON 后整文件写 flow")
    add_launcher(child)
    add_project(child)
    child.add_argument("--path", required=True, help="项目内相对路径")
    child.add_argument("--from", dest="from_path", default=None, help="从本地 UTF-8 文件读")
    child.add_argument("source", nargs="?", default=None, help="写 - 表示从 stdin 读")
    child.add_argument("--force", action="store_true", help="跳过 JSON 合法性检查")
    child.set_defaults(func=cmd_put)

    child = sub.add_parser("validate", help="校验项目内 TARGET", description="校验项目内 TARGET")
    add_launcher(child)
    add_project(child)
    child.add_argument("target", help="项目内相对路径，如 flows/demo.flow")
    child.set_defaults(func=cmd_validate)

    child = sub.add_parser("run", help="执行项目内 TARGET", description="执行项目内 TARGET")
    add_launcher(child)
    add_project(child)
    child.add_argument("target", help="项目内相对路径，如 flows/demo.flow")
    child.add_argument("--timeout", type=_seconds, default=None, help="客户端超时秒数（默认不限）")
    child.set_defaults(func=cmd_run)
    return parser


def _dispatch(args):
    if args.command == "put":
        args.stdin = args.source == "-"
        if args.source is not None and args.source != "-":
            raise UsageError(["put 的第三个位置参数只接受 -（读 stdin）"])
    return args.func(args)


if __name__ == "__main__":
    sys.exit(entry(build_parser(), _dispatch))
