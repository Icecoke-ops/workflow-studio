"""dataio 插件组件测试：CSV / Excel 读写与路径里的 ${变量} 展开。

直接运行：python tests/test_dataio.py
"""

import os
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from iceengine.errors import ExecutionError

from _harness import (
    check,
    env_guard,
    expect_raises,
    get_registry,
    invoke,
    node,
    run_cases,
    run_workflow,
    source_node,
)


def table(plugin, name, config=None, **inputs):
    return invoke(get_registry(), plugin, name, config, **inputs)["table"]


# ---- LoadCSV ----

def case_load_csv_plain():
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "data.csv"
        path.write_text("x,y\n1,2\n3,4\n", encoding="utf-8")
        result = table("dataio", "LoadCSV", {"path": str(path)})
    check(list(result.columns) == ["x", "y"], f"列名不对：{list(result.columns)}")
    check(list(result["x"]) == [1, 3], f"数据不对：{result['x'].tolist()}")


def case_load_csv_sep():
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "data.txt"
        path.write_text("x;y\n1;2\n", encoding="utf-8")
        result = table("dataio", "LoadCSV", {"path": str(path), "sep": ";"})
    check(list(result.columns) == ["x", "y"], f"分号分隔没生效：{list(result.columns)}")


def case_load_csv_no_header():
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "data.csv"
        path.write_text("1,2\n3,4\n", encoding="utf-8")
        result = table("dataio", "LoadCSV", {"path": str(path), "header": False})
    check(
        list(result.columns) == [0, 1],
        f"header=False 时列名应是 0、1：{list(result.columns)}",
    )
    check(len(result) == 2, f"应读到 2 行：{len(result)}")


def case_load_csv_gbk():
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "data.csv"
        path.write_bytes("名称,值\n甲,1\n".encode("gbk"))
        result = table("dataio", "LoadCSV", {"path": str(path), "encoding": "gbk"})
    check(list(result.columns) == ["名称", "值"], f"中文列名不对：{list(result.columns)}")
    check(result["名称"].iloc[0] == "甲", f"中文内容不对：{result['名称'].tolist()}")


# ---- LoadExcel ----

def _write_workbook(path):
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame({"a": [1, 2]}).to_excel(writer, sheet_name="First", index=False)
        pd.DataFrame({"b": [3, 4]}).to_excel(writer, sheet_name="Second", index=False)


def case_load_excel_default_sheet():
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "book.xlsx"
        _write_workbook(path)
        result = table("dataio", "LoadExcel", {"path": str(path)})
    check(list(result.columns) == ["a"], f"默认应读第一个 sheet：{list(result.columns)}")


def case_load_excel_named_sheet():
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "book.xlsx"
        _write_workbook(path)
        result = table("dataio", "LoadExcel", {"path": str(path), "sheet": "Second"})
    check(list(result.columns) == ["b"], f"指定 sheet 没生效：{list(result.columns)}")


# ---- SaveCSV ----

def case_save_csv_empty_output():
    """SaveCSV 输出端口为空，执行器必须接受 {}；回读内容要与写入一致。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        written = Path(tmp) / "out.csv"
        raw = {
            "name": "save",
            "nodes": [
                source_node(tmp),
                node(
                    "n2",
                    "dataio",
                    "SaveCSV",
                    {"path": str(written)},
                    {"data": {"from": "n1", "port": "table"}},
                ),
            ],
        }
        results = run_workflow(get_registry(), raw)
        check(results["n2"].outputs == {}, f"空输出应为 {{}}：{results['n2'].outputs}")
        check(written.is_file(), f"应写出 {written}")
        original = results["n1"].outputs["table"]
        back = table("dataio", "LoadCSV", {"path": str(written)})
    check(list(back.columns) == list(original.columns), "回读列名应与写入一致")
    check(
        np.allclose(back.to_numpy(dtype=float), original.to_numpy(dtype=float)),
        "回读数据应与写入一致",
    )


# ---- SaveCSV / SaveExcel：父目录自动创建 ----

def case_save_csv_creates_parent_dir():
    """父目录不存在时自建：写盘成功、目录出现、回读一致。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        written = Path(tmp) / "no_such_dir" / "sub" / "out.csv"
        check(not written.parent.exists(), f"前置条件：父目录不应存在：{written.parent}")
        frame = pd.DataFrame({"x": [1, 3], "y": [2, 4]})
        invoke(get_registry(), "dataio", "SaveCSV", {"path": str(written)}, data=frame)
        check(written.is_file(), f"SaveCSV 应写出 {written}")
        check(written.parent.is_dir(), f"SaveCSV 应自动创建父目录：{written.parent}")
        back = table("dataio", "LoadCSV", {"path": str(written)})
    check(list(back.columns) == ["x", "y"], f"回读列名不对：{list(back.columns)}")
    check(list(back["x"]) == [1, 3], f"回读数据不对：{back['x'].tolist()}")


def case_save_excel_creates_parent_dir():
    """父目录不存在时自建：写盘成功、目录出现、回读一致。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        written = Path(tmp) / "no_such_dir" / "sub" / "out.xlsx"
        check(not written.parent.exists(), f"前置条件：父目录不应存在：{written.parent}")
        invoke(
            get_registry(),
            "dataio",
            "SaveExcel",
            {"path": str(written), "sheet": "Auto"},
            data=pd.DataFrame({"a": [1, 2]}),
        )
        check(written.is_file(), f"SaveExcel 应写出 {written}")
        check(written.parent.is_dir(), f"SaveExcel 应自动创建父目录：{written.parent}")
        back = table("dataio", "LoadExcel", {"path": str(written), "sheet": "Auto"})
    check(list(back.columns) == ["a"], f"回读列名不对：{list(back.columns)}")
    check(list(back["a"]) == [1, 2], f"回读数据不对：{back['a'].tolist()}")


def case_save_excel_keeps_other_sheets():
    """写同名 sheet 只替换它自己，工作簿里的其他 sheet 不能被整本冲掉。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "book.xlsx"
        _write_workbook(path)
        invoke(
            get_registry(),
            "dataio",
            "SaveExcel",
            {"path": str(path), "sheet": "First"},
            data=pd.DataFrame({"a": [9, 8, 7]}),
        )
        sheets = pd.read_excel(path, sheet_name=None)
    check(set(sheets) == {"First", "Second"}, f"工作表集合变了：{sorted(sheets)}")
    check(list(sheets["First"]["a"]) == [9, 8, 7], "同名工作表应被替换")
    check(list(sheets["Second"]["b"]) == [3, 4], "其他工作表不能被覆盖")


def _assert_parent_create_fails(component, filename):
    """中间段是文件时建目录失败：报「创建父目录失败」并带出错的那段路径。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        blocker = Path(tmp) / "blocker"
        blocker.write_text("not a dir", encoding="utf-8")
        target = blocker / "sub" / filename
        exc = expect_raises(
            ValueError,
            lambda: invoke(
                get_registry(),
                "dataio",
                component,
                {"path": str(target)},
                data=pd.DataFrame({"x": [1]}),
            ),
            "创建父目录失败",
            str(target.parent),
            str(blocker),
        )
    check("写入失败" not in str(exc), f"建目录失败应报创建父目录，而不是写入失败：{exc}")


def case_save_csv_create_parent_fails():
    _assert_parent_create_fails("SaveCSV", "out.csv")


def case_save_excel_create_parent_fails():
    _assert_parent_create_fails("SaveExcel", "out.xlsx")


# ---- 路径里的 ${变量} ----

def case_workspace_expanded():
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp, env_guard():
        (Path(tmp) / "data.csv").write_text("x,y\n1,2\n3,4\n", encoding="utf-8")
        os.environ["workspace"] = tmp
        raw = {
            "name": "csv",
            "nodes": [
                node(
                    "n1",
                    "dataio",
                    "LoadCSV",
                    {"path": "${workspace}/data.csv"},
                )
            ],
        }
        results = run_workflow(get_registry(), raw)
        result = results["n1"].outputs["table"]
    check(list(result.columns) == ["x", "y"], f"列名不对：{list(result.columns)}")
    check(list(result["x"]) == [1, 3], f"数据不对：{list(result['x'])}")


def case_undefined_env_fails():
    with env_guard():
        os.environ.pop("ENGINE_CSV_NOPE", None)
        raw = {
            "name": "csv",
            "nodes": [
                node(
                    "n1",
                    "dataio",
                    "LoadCSV",
                    {"path": "${ENGINE_CSV_NOPE}/data.csv"},
                )
            ],
        }
        expect_raises(
            ExecutionError,
            lambda: run_workflow(get_registry(), raw),
            "初始化失败",
            "n1",
            "环境变量未定义",
            "ENGINE_CSV_NOPE",
        )


# ---- 数据库连接 / 查询：只读事务必须在本轮结束 -------------------------

class _FakeCursor:
    """只够 QueryTable 用的假游标：execute 后给出列名与行。"""

    def __init__(self, rows=((1,),), error=None):
        self.description = None
        self.rows = list(rows)
        self.error = error
        self.closed = False

    def execute(self, sql):
        if self.error is not None:
            raise self.error
        self.description = [("value",)]
        return len(self.rows)

    def fetchall(self):
        return list(self.rows)

    def close(self):
        self.closed = True


class _FakeRaw:
    """驱动连接的最小替身：只统计 rollback，不连真库。"""

    def __init__(self, cursor):
        self.cursor_handle = cursor
        self.rollbacks = 0

    def cursor(self):
        return self.cursor_handle

    def rollback(self):
        self.rollbacks += 1

    def ping(self, *args, **kwargs):
        pass


class _FakeDb:
    """QueryTable 眼里的连接对象：记录 begin/end 的调用顺序。"""

    def __init__(self, cursor):
        self.label = "MySQL"
        self.timeout = 15
        self._cursor = cursor
        self.calls = []

    def cursor(self):
        self.calls.append("cursor")
        return self._cursor

    def begin_read_only(self, cursor):
        self.calls.append("begin")

    def end_read_only(self):
        self.calls.append("end")


def case_read_only_transaction_rolls_back():
    """MySQL / SQL Server / Oracle 的只读查询都必须回滚，别把事务留给下一轮。"""
    get_registry()  # 插件根挂上 sys.path 后才能直接 import 插件模块
    from dataio.impl.connection import Connection

    for dialect in ("mysql", "sqlserver", "oracle"):
        raw = _FakeRaw(_FakeCursor())
        Connection(raw, dialect, "h:1/db", 15, dialect).end_read_only()
        check(raw.rollbacks == 1, f"{dialect}: 结束只读必须回滚，实际 {raw.rollbacks} 次")


def case_alive_sqlserver_rolls_back():
    """SQL Server 的 SELECT 1 探活会开隐式事务，探活后要立刻回滚。"""
    get_registry()
    from dataio.impl.connection import Connection

    raw = _FakeRaw(_FakeCursor())
    connection = Connection(raw, "SQL Server", "h:1/db", 15, "sqlserver")
    check(connection.alive() is True, "假驱动应探活成功")
    check(raw.rollbacks == 1, f"探活后应回滚隐式事务，实际 {raw.rollbacks} 次")
    check(raw.cursor_handle.closed, "探活游标应关闭")


def case_query_ends_transaction_on_success():
    get_registry()
    from dataio.impl.query import QueryTable

    cursor = _FakeCursor(rows=((1,), (2,)))
    db = _FakeDb(cursor)
    result = QueryTable({"sql": "SELECT 1"}).invoke(db)
    check(list(result["table"]["value"]) == [1, 2], f"查询结果不对：{result['table']}")
    check(db.calls == ["cursor", "begin", "end"], f"调用顺序不对：{db.calls}")
    check(cursor.closed, "查询结束应关闭游标")


def case_query_ends_transaction_on_error():
    get_registry()
    from dataio.impl.query import QueryTable

    cursor = _FakeCursor(error=RuntimeError("boom"))
    db = _FakeDb(cursor)
    expect_raises(
        ValueError,
        lambda: QueryTable({"sql": "SELECT 1"}).invoke(db),
        "查询 MySQL 失败",
        "boom",
    )
    check(db.calls == ["cursor", "begin", "end"], f"失败也要结束事务：{db.calls}")
    check(cursor.closed, "失败也要关闭游标")


def case_oracle_fetch_lobs_default():
    """oracledb 26 的 Connection 已没有 fetch_lobs，只能改 defaults。"""
    get_registry()
    from dataio.impl.connection import _configure_oracledb

    import oracledb

    _configure_oracledb(oracledb)
    check(oracledb.defaults.fetch_lobs is False, "应关闭 LOB 惰性读取（真实驱动）")

    class _FakeOracle:
        class defaults:
            fetch_lobs = True

    _configure_oracledb(_FakeOracle)
    check(_FakeOracle.defaults.fetch_lobs is False, "假驱动也应被关闭")
    _configure_oracledb(object())  # 没有 defaults 的极老驱动不能崩


CASES = [
    ("LoadCSV 正常读取", case_load_csv_plain),
    ("LoadCSV 自定义分隔符", case_load_csv_sep),
    ("LoadCSV header=False", case_load_csv_no_header),
    ("LoadCSV GBK 编码", case_load_csv_gbk),
    ("LoadExcel 默认读第一个 sheet", case_load_excel_default_sheet),
    ("LoadExcel 指定 sheet", case_load_excel_named_sheet),
    ("SaveCSV 空输出被接受且回读一致", case_save_csv_empty_output),
    ("SaveCSV 父目录不存在时自建并回读一致", case_save_csv_creates_parent_dir),
    ("SaveExcel 父目录不存在时自建并回读一致", case_save_excel_creates_parent_dir),
    ("SaveExcel 只替换同名 sheet，其他 sheet 保留", case_save_excel_keeps_other_sheets),
    ("SaveCSV 建目录失败报「创建父目录失败」并带路径", case_save_csv_create_parent_fails),
    ("SaveExcel 建目录失败报「创建父目录失败」并带路径", case_save_excel_create_parent_fails),
    ("${workspace} 展开后能读到 CSV", case_workspace_expanded),
    ("未定义变量导致执行失败且提示变量名", case_undefined_env_fails),
    ("三个方言的只读查询都会回滚事务", case_read_only_transaction_rolls_back),
    ("SQL Server 探活后回滚隐式事务", case_alive_sqlserver_rolls_back),
    ("QueryTable 成功后结束事务并关游标", case_query_ends_transaction_on_success),
    ("QueryTable 失败也结束事务并关游标", case_query_ends_transaction_on_error),
    ("Oracle 关闭 LOB 惰性读取", case_oracle_fetch_lobs_default),
]


def main():
    return run_cases("dataio", CASES)


if __name__ == "__main__":
    sys.exit(main())
