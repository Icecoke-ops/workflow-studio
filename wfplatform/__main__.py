"""平台命令行：默认启动 HTTP 服务；保留 list / submit / info / run / delete。

``python -m wfplatform``               启动服务（Ctrl+C 退出并停掉所有子进程）
``python -m wfplatform list``          列出已提交的图
``python -m wfplatform submit <zip>``  提交图包
``python -m wfplatform info <uuid>``   查看一张图
``python -m wfplatform run <uuid>``    执行一次
``python -m wfplatform delete <uuid>`` 删除图

CLI 子命令是短命进程：命令结束就停掉所有子进程；常驻服务用默认入口。
"""

import argparse
import json
import sys
import time

from . import config
from .manager import Manager, ManagerError


def _force_utf8(stream):
    """Windows 上输出被重定向时默认按 cp936 编码，中文会变乱码。"""
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _print_meta(meta):
    print(f"{meta['uuid']}  {meta['status']:<12} {meta['name']}")
    if meta.get("error"):
        print(f"  错误：{meta['error']}")
    last = meta.get("last_result")
    if last:
        print(
            f"  最近一次：ok={last.get('ok')} "
            f"run_id={last.get('run_id')} {last.get('duration_ms')} ms"
        )


def _wait_settled(manager, graph_uuid, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        meta = manager.get(graph_uuid)
        if meta["status"] not in ("pending", "initializing"):
            return meta
        time.sleep(0.1)
    return manager.get(graph_uuid)


def _serve():
    from .server import serve

    manager = Manager()
    manager.recover()
    try:
        serve(manager)
    finally:
        manager.close()
    return 0


def main(argv=None):
    _force_utf8(sys.stdout)
    _force_utf8(sys.stderr)
    parser = argparse.ArgumentParser(
        prog="python -m wfplatform",
        description="workflow-studio 运行平台（不带子命令时启动 HTTP 服务）",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("list", help="列出已提交的图")

    submit = sub.add_parser("submit", help="提交图 zip，分配 UUID 并后台初始化")
    submit.add_argument("zip")
    submit.add_argument("--name", default="", help="图名（默认取 flow.json 的 name）")
    submit.add_argument(
        "--wait", action="store_true", help="等初始化结束再退出（否则只确认受理）"
    )

    info = sub.add_parser("info", help="查看一张图")
    info.add_argument("uuid")

    run = sub.add_parser("run", help="执行一次，打印结构化 JSON")
    run.add_argument("uuid")

    delete = sub.add_parser("delete", help="删除图：停子进程 + 删目录")
    delete.add_argument("uuid")

    args = parser.parse_args(argv)
    if args.command is None:
        return _serve()

    manager = Manager()
    manager.recover()
    try:
        if args.command == "list":
            graphs = manager.list()
            if not graphs:
                print("（没有图）")
            for meta in graphs:
                _print_meta(meta)
            return 0
        if args.command == "submit":
            meta = manager.submit(args.zip, args.name)
            if args.wait:
                meta = _wait_settled(manager, meta["uuid"], config.INIT_TIMEOUT + 10)
            _print_meta(meta)
            return 0 if meta["status"] != "error" else 1
        if args.command == "info":
            _print_meta(manager.get(args.uuid))
            return 0
        if args.command == "run":
            result = manager.run(args.uuid)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        if args.command == "delete":
            meta = manager.delete(args.uuid)
            print(f"已删除 {meta['uuid']}")
            return 0
    except ManagerError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    finally:
        manager.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
