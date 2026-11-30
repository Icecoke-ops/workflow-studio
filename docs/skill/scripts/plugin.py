"""插件与组件：list / schema。

    python scripts/plugin.py list   --project AbCdEf
    python scripts/plugin.py schema --project AbCdEf table.SelectColumns

项目用 ID 寻址（project.py list 拿）。stdout 只输出 JSON。
退出码：0 成功、1 失败、2 参数错误。
"""

import sys

from _client import (
    CliError,
    JsonArgumentParser,
    UsageError,
    add_launcher,
    add_project,
    entry,
    http_call,
    project_base,
)

MAX_CANDIDATES = 20


def _plugins(args):
    return http_call(project_base(args), "GET", "/api/plugins").get("plugins", [])


def cmd_list(args):
    plugins = []
    for plugin in _plugins(args):
        plugins.append(
            {
                "name": plugin.get("name"),
                "title": plugin.get("title"),
                "components": [
                    {
                        "name": component.get("name"),
                        "title": component.get("title"),
                        "desc": component.get("desc"),
                    }
                    for component in plugin.get("components", [])
                ],
            }
        )
    return {"ok": True, "plugins": plugins}


def cmd_schema(args):
    ref = args.component
    plugin_name, _, component_name = ref.partition(".")
    if not plugin_name or not component_name:
        raise UsageError(["组件要写成 plugin.component，例如 table.SelectColumns"])
    plugins = _plugins(args)
    for plugin in plugins:
        if plugin.get("name") != plugin_name:
            continue
        for component in plugin.get("components", []):
            if component.get("name") == component_name:
                return {
                    "ok": True,
                    "component": ref,
                    "config_schema": component.get("config_schema", {}),
                    "input_schema": component.get("input_schema", {}),
                    "output_schema": component.get("output_schema", {}),
                }

    candidates = [
        f"{plugin.get('name')}.{component.get('name')}"
        for plugin in plugins
        for component in plugin.get("components", [])
    ]
    shown = ", ".join(candidates[:MAX_CANDIDATES])
    raise CliError(
        [f"组件 {ref} 不存在；可用（前 {min(len(candidates), MAX_CANDIDATES)} 个）：{shown}"]
    )


def build_parser():
    parser = JsonArgumentParser(prog="plugin.py", description="workflow-studio 插件与组件")
    add_launcher(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    child = sub.add_parser("list", help="列出插件与组件（不含 schema）", description="列出插件与组件（不含 schema）")
    add_launcher(child)
    add_project(child)
    child.set_defaults(func=cmd_list)

    child = sub.add_parser("schema", help="打印一个组件的三个 schema", description="打印一个组件的三个 schema")
    add_launcher(child)
    add_project(child)
    child.add_argument("component", help="plugin.component，例如 table.SelectColumns")
    child.set_defaults(func=cmd_schema)
    return parser


def _dispatch(args):
    return args.func(args)


if __name__ == "__main__":
    sys.exit(entry(build_parser(), _dispatch))
