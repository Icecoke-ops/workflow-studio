"""项目级操作：list / info / restart。

    python scripts/project.py list
    python scripts/project.py info    --project AbCdEf
    python scripts/project.py restart --project AbCdEf

项目由宿主/前端打开与关闭；脚本只操作**已打开**的项目，不提供 open / close。
stdout 只输出 JSON，项目字段只有 id/name/port/url，**不输出 root / pid**。
退出码：0 成功、1 失败、2 参数错误。
"""

import sys

from _client import (
    JsonArgumentParser,
    add_launcher,
    add_project,
    entry,
    http_call,
    launcher_url,
    missing_project,
    project_base,
    project_id,
    project_ids,
    public_project,
)


def cmd_list(args):
    payload = http_call(launcher_url(args), "GET", "/api/projects")
    projects = [
        public_project(item)
        for item in payload.get("projects") or []
        if isinstance(item, dict)
    ]
    return {"ok": True, "projects": projects}


def cmd_info(args):
    pid = project_id(args)
    base = project_base(args)
    health = http_call(base, "GET", "/api/health")
    info = http_call(base, "GET", "/api/project")
    counts = info.get("plugins") or {}
    # skipped 的原始 path 是宿主机绝对路径，只留 file/reason/source
    skipped = [
        {key: item.get(key) for key in ("file", "reason", "source")}
        for item in info.get("skipped") or []
    ]
    return {
        "ok": True,
        "id": pid,
        "name": info.get("name"),
        "engine": health.get("engine"),
        "plugins": health.get("plugins"),
        "components": health.get("components"),
        "global": counts.get("global"),
        "project": counts.get("project"),
        "skipped": skipped,
    }


def cmd_restart(args):
    launcher, pid = launcher_url(args), project_id(args)
    known = project_ids(launcher)
    if pid not in known:
        raise missing_project(pid, known)
    payload = http_call(launcher, "POST", "/api/projects/restart", {"id": pid})
    return {"ok": True, "project": public_project(payload.get("project") or {})}


def build_parser():
    parser = JsonArgumentParser(prog="project.py", description="workflow-studio 项目管理")
    add_launcher(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    child = sub.add_parser("list", help="列出已打开的项目（id/name/port/url）", description="列出已打开的项目（id/name/port/url）")
    add_launcher(child)
    child.set_defaults(func=cmd_list)

    for name, func, text in (
        ("info", cmd_info, "引擎版本、插件/组件计数、skipped"),
        ("restart", cmd_restart, "重启项目（刷新插件 schema / 计数快照）"),
    ):
        child = sub.add_parser(name, help=text, description=text)
        add_launcher(child)
        add_project(child)
        child.set_defaults(func=func)
    return parser


def _dispatch(args):
    return args.func(args)


if __name__ == "__main__":
    sys.exit(entry(build_parser(), _dispatch))
