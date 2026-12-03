"""端到端自检：开/关项目走 HTTP（宿主行为），项目内操作全部走 scripts/ 的命令。

    在 skill 目录（workflow-studio/）下运行：python examples/e2e.py --launcher http://127.0.0.1:8765

前置：launcher 已在跑。脚本自己用 tempfile 建项目目录并用 HTTP 打开它、拿项目 ID；
之后七步里的项目内操作全部按 ID 走 scripts/，最后用 HTTP 关闭并确认列表里没有它。
任何一步不符就非零退出。
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL_DIR / "scripts"
FLOW_TEMPLATE = SKILL_DIR / "flows" / "three_nodes.flow"
DATA_CSV = "a,b\n1,2\n3,4\n"


def _run(script, *args):
    """跑一个 scripts/*.py，stdout/stderr 落到临时文件（避免管道），返回 (out, err, code)。"""
    out_fd, out_path = tempfile.mkstemp(prefix="wfs-e2e-", suffix=".out")
    err_fd, err_path = tempfile.mkstemp(prefix="wfs-e2e-", suffix=".err")
    try:
        with os.fdopen(out_fd, "w", encoding="utf-8") as out_file, os.fdopen(
            err_fd, "w", encoding="utf-8"
        ) as err_file:
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / script), *[str(item) for item in args]],
                cwd=str(SKILL_DIR),
                stdout=out_file,
                stderr=err_file,
            )
        out = Path(out_path).read_text(encoding="utf-8")
        err = Path(err_path).read_text(encoding="utf-8")
    finally:
        for path in (out_path, err_path):
            try:
                os.unlink(path)
            except OSError:
                pass
    return out, err, proc.returncode


def cli_json(script, *args):
    out, err, code = _run(script, *args)
    if code != 0:
        raise AssertionError(f"{script} 退出码 {code}；stdout={out!r} stderr={err!r}")
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"{script} 输出不是 JSON：{exc}；{out!r}") from None


def http_json(launcher, method, path, payload=None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(launcher + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise AssertionError(f"{method} {path} → HTTP {exc.code}：{body}") from None


def find_project(launcher, pid):
    for item in http_json(launcher, "GET", "/api/projects").get("projects", []):
        if item.get("id") == pid:
            return item
    raise AssertionError(f"launcher 列表里没有 id {pid} 的项目")


def main():
    parser = argparse.ArgumentParser(description="workflow-studio 端到端自检（项目内操作走 scripts/）")
    parser.add_argument("--launcher", default="http://127.0.0.1:8765")
    args = parser.parse_args()
    launcher = args.launcher.rstrip("/")
    root = Path(tempfile.mkdtemp(prefix="ws-skill-e2e-"))
    project_id = None

    try:
        # 1. 宿主用 HTTP 打开项目，之后一律按 ID 操作 + 写输入文件
        opened = http_json(launcher, "POST", "/api/projects", {"path": str(root)})
        assert opened.get("ok"), opened
        info = opened["project"]
        project_id = info["id"]
        assert Path(info["root"]).resolve() == root.resolve(), (info["root"], root)
        seeded = cli_json(
            "file.py", "write", "--project", project_id, "--launcher", launcher,
            "--path", "data.csv", "--text", DATA_CSV,
        )
        assert seeded["ok"] and seeded["size"] == len(DATA_CSV.encode("utf-8")), seeded
        print(f"[1/7] 打开项目 {info['name']}（id {project_id}）→ {info['url']}（已写入 data.csv）")

        # 2. 插件：清单 + 单个 schema + 概况
        summary = cli_json("project.py", "info", "--project", project_id, "--launcher", launcher)
        assert summary["plugins"] >= 1 and summary["components"] >= 1, summary
        assert "root" not in summary and "pid" not in summary, summary
        catalog = cli_json("plugin.py", "list", "--project", project_id, "--launcher", launcher)
        names = {
            (plugin["name"], component["name"])
            for plugin in catalog["plugins"]
            for component in plugin["components"]
        }
        for wanted in (("dataio", "LoadCSV"), ("table", "SelectColumns"), ("dataio", "SaveCSV")):
            assert wanted in names, wanted
        schema = cli_json(
            "plugin.py", "schema", "--project", project_id, "--launcher", launcher,
            "table.SelectColumns",
        )
        assert schema["input_schema"]["data"]["types"] == ["std_1.0@table"], schema
        assert schema["output_schema"]["table"]["type"] == "std_1.0@table", schema
        print(f"[2/7] 插件 {summary['plugins']} 个 / 组件 {summary['components']} 个")

        # 3. 建 flow：mkdir → stat(missing) → put(模板) → stat 对账 → get 原文一致；顺带 rename/delete/ls
        cli_json("file.py", "mkdir", "--project", project_id, "--launcher", launcher, "--path", "flows")
        before = cli_json(
            "file.py", "stat", "--project", project_id, "--launcher", launcher, "--path", "flows/demo.flow"
        )
        assert before["kind"] == "missing", before
        put = cli_json(
            "flow.py", "put", "--project", project_id, "--launcher", launcher,
            "--path", "flows/demo.flow", "--from", FLOW_TEMPLATE,
        )
        assert put["ok"] and put["size"] == FLOW_TEMPLATE.stat().st_size, put
        after = cli_json(
            "file.py", "stat", "--project", project_id, "--launcher", launcher, "--path", "flows/demo.flow"
        )
        assert after["kind"] == "file" and after["mtime_ns"] == put["mtime_ns"], (after, put)
        got, got_err, got_code = _run(
            "flow.py", "get", "--project", project_id, "--launcher", launcher, "--path", "flows/demo.flow"
        )
        assert got_code == 0, got_err
        assert got == FLOW_TEMPLATE.read_text(encoding="utf-8"), "get 与模板原文不一致"
        assert cli_json(
            "file.py", "write", "--project", project_id, "--launcher", launcher,
            "--path", "scratch.txt", "--text", "x",
        )["ok"]
        renamed = cli_json(
            "file.py", "rename", "--project", project_id, "--launcher", launcher,
            "--path", "scratch.txt", "--name", "scratch2.txt",
        )
        assert renamed["path"] == "scratch2.txt", renamed
        assert cli_json(
            "file.py", "delete", "--project", project_id, "--launcher", launcher, "--path", "scratch2.txt"
        )["ok"]
        listing = cli_json(
            "file.py", "ls", "--project", project_id, "--launcher", launcher, "--path", "flows"
        )
        assert any(item["name"] == "demo.flow" for item in listing["entries"]), listing
        print("[3/7] flow 已写入，stat/get 与模板一致（rename/delete/ls 已演练）")

        # 4. 校验
        report = cli_json(
            "flow.py", "validate", "--project", project_id, "--launcher", launcher, "flows/demo.flow"
        )
        assert report["ok"], report["errors"]
        assert report["order"] == ["load", "select", "save"], report["order"]
        print(f"[4/7] 校验通过，顺序 {report['order']}")

        # 5. 执行 + 读结果文件
        result = cli_json(
            "flow.py", "run", "--project", project_id, "--launcher", launcher, "flows/demo.flow"
        )
        assert result["ok"], result["errors"]
        assert [node["id"] for node in result["nodes"]] == ["load", "select", "save"], result["nodes"]
        assert "DataFrame 2 行" in result["nodes"][0]["outputs"]["table"]
        saved = cli_json(
            "file.py", "read", "--project", project_id, "--launcher", launcher, "--path", "result.csv"
        )
        assert saved.get("ok") and saved.get("text") is not None, saved
        # pandas 在 Windows 上按 os.linesep 写行尾，统一成 \n 再比较
        assert saved["text"].replace("\r\n", "\n") == "a\n1\n3\n", repr(saved["text"])
        print("[5/7] 执行成功，结果文件内容正确")

        # 6. 重启（验证重启能力；插件代码改动下次 run/validate 即重扫，不必重启；端口不变、pid 变；脚本输出不含 pid，用 HTTP 核对）
        pid_before = find_project(launcher, project_id)["pid"]
        restarted = cli_json("project.py", "restart", "--project", project_id, "--launcher", launcher)
        assert restarted["project"]["id"] == project_id, restarted
        assert restarted["project"]["url"] == info["url"], restarted
        assert "root" not in restarted["project"] and "pid" not in restarted["project"], restarted
        pid_after = find_project(launcher, project_id)["pid"]
        assert pid_after != pid_before, (pid_before, pid_after)
        print(f"[6/7] 重启完成，pid {pid_before} → {pid_after}")

        # 7. 宿主用 HTTP 关闭，并确认 list 里没有它、字段只有 id/name/port/url
        closed = http_json(launcher, "POST", "/api/projects/close", {"id": project_id})
        assert closed.get("ok"), closed
        remaining = cli_json("project.py", "list", "--launcher", launcher)
        assert project_id not in [item["id"] for item in remaining["projects"]], remaining
        for item in remaining["projects"]:
            assert set(item) == {"id", "name", "port", "url"}, item
        project_id = None
        print("[7/7] 关闭完成")
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    finally:
        if project_id:
            try:
                http_json(launcher, "POST", "/api/projects/close", {"id": project_id})
            except Exception:
                pass
        shutil.rmtree(root, ignore_errors=True)

    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
