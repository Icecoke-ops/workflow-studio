"""项目内文件操作：ls / read / write / mkdir / rename / delete / stat。

    python scripts/file.py ls     --project AbCdEf --path flows
    python scripts/file.py read   --project AbCdEf --path data.csv
    python scripts/file.py write  --project AbCdEf --path data.csv --text "a,b"
    python scripts/file.py write  --project AbCdEf --path data.csv -     # 读 stdin
    python scripts/file.py stat   --project AbCdEf --path data.csv

项目用 ID 寻址（project.py list 拿）。stdout 只输出 JSON。
退出码：0 成功、1 失败、2 参数错误。
"""

import sys

from _client import (
    JsonArgumentParser,
    UsageError,
    add_launcher,
    add_project,
    entry,
    http_call,
    project_base,
    quote_path,
    read_local_text,
)


def cmd_ls(args):
    return http_call(project_base(args), "GET", "/api/tree?path=" + quote_path(args.path))


def cmd_read(args):
    payload = http_call(project_base(args), "GET", "/api/file?path=" + quote_path(args.path))
    if payload.get("kind") == "text":
        return {
            "ok": True,
            "path": payload.get("path"),
            "size": payload.get("size"),
            "text": payload.get("text"),
        }
    return payload


def _source_text(args):
    given = [args.text is not None, args.from_path is not None, args.stdin]
    if sum(given) != 1:
        raise UsageError(["write 需要 --text、--from 或 -（读 stdin）三选一"])
    if args.text is not None:
        return args.text
    if args.from_path is not None:
        return read_local_text(args.from_path)
    try:
        return sys.stdin.buffer.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UsageError([f"stdin 不是 UTF-8：{exc}"]) from None


def cmd_write(args):
    text = _source_text(args)
    return http_call(project_base(args), "POST", "/api/file", {"path": args.path, "text": text})


def cmd_mkdir(args):
    return http_call(project_base(args), "POST", "/api/mkdir", {"path": args.path})


def cmd_rename(args):
    return http_call(
        project_base(args), "POST", "/api/rename", {"path": args.path, "new_name": args.name}
    )


def cmd_delete(args):
    return http_call(project_base(args), "POST", "/api/delete", {"path": args.path})


def cmd_stat(args):
    return http_call(project_base(args), "GET", "/api/stat?path=" + quote_path(args.path))


def build_parser():
    parser = JsonArgumentParser(prog="file.py", description="workflow-studio 项目文件操作")
    add_launcher(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name, func, text, *, path_default=None):
        child = sub.add_parser(name, help=text, description=text)
        add_launcher(child)
        add_project(child)
        if path_default is not None:
            child.add_argument("--path", default=path_default, help="项目内相对路径（空串=项目根）")
        else:
            child.add_argument("--path", required=True, help="项目内相对路径（正斜杠）")
        child.set_defaults(func=func)
        return child

    command("ls", cmd_ls, "列出项目内一层目录与文件", path_default="")
    command("read", cmd_read, "读文本文件")
    write = command("write", cmd_write, "新建或整文件覆盖写文本")
    write.add_argument("--text", default=None, help="直接给文本")
    write.add_argument("--from", dest="from_path", default=None, help="从本地 UTF-8 文件读")
    write.add_argument("source", nargs="?", default=None, help="写 - 表示从 stdin 读")
    command("mkdir", cmd_mkdir, "新建目录（父目录必须已存在）")
    rename = command("rename", cmd_rename, "同目录内重命名")
    rename.add_argument("--name", required=True, help="新名字（单段，不含分隔符）")
    command("delete", cmd_delete, "删除文件或空目录")
    command("stat", cmd_stat, "只查文件版本（kind/size/mtime_ns）")
    return parser


def _dispatch(args):
    if args.command == "write":
        args.stdin = args.source == "-"
        if args.source is not None and args.source != "-":
            raise UsageError(["write 的第三个位置参数只接受 -（读 stdin）"])
    return args.func(args)


if __name__ == "__main__":
    sys.exit(entry(build_parser(), _dispatch))
