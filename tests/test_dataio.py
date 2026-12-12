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


def case_load_csv_empty_file():
    """0 字节 CSV 给中文提示并带路径，别抛 pandas 的 No columns 原文。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "empty.csv"
        path.write_bytes(b"")
        exc = expect_raises(
            ValueError,
            lambda: table("dataio", "LoadCSV", {"path": str(path)}),
            "CSV 文件为空",
            str(path),
        )
    check("No columns" not in str(exc), f"应换成中文提示：{exc}")


def case_load_csv_header_only():
    """只有表头是合法的空表：列名要读到，不能被「空文件」包装吞掉。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "header.csv"
        path.write_text("x,y\n", encoding="utf-8")
        result = table("dataio", "LoadCSV", {"path": str(path)})
    check(list(result.columns) == ["x", "y"], f"表头应保留为列名：{list(result.columns)}")
    check(len(result) == 0, f"应读到 0 行：{len(result)}")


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


def case_load_excel_rejects_xls():
    """旧版 .xls 必须在读之前就拒绝，别把 xlrd 的英文安装提示抛给用户。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "Legacy.XLS"  # 后缀大小写不敏感
        path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 16)
        exc = expect_raises(
            ValueError,
            lambda: table("dataio", "LoadExcel", {"path": str(path)}),
            "不支持旧版 .xls",
            "只支持 .xlsx/.xlsm",
            "另存为 xlsx",
        )
    check("xlrd" not in str(exc), f"不该把 xlrd 的依赖提示抛给用户：{exc}")


def case_load_excel_missing_sheet_friendly():
    """工作表名写错时给中文提示，保留表名，且不泄露宿主机路径。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        path = Path(tmp) / "book.xlsx"
        _write_workbook(path)
        exc = expect_raises(
            ValueError,
            lambda: table("dataio", "LoadExcel", {"path": str(path), "sheet": "NoSuch"}),
            "工作表「NoSuch」不存在",
        )
        check("Worksheet named" not in str(exc), f"应换成中文提示：{exc}")
        check(tmp not in str(exc), f"错误信息不该带宿主机路径：{exc}")


# ---- SaveCSV ----

def case_save_csv_utf8_sig():
    """utf-8-sig 写出的文件带 BOM，回读中文与列名都不乱。"""
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        written = Path(tmp) / "bom.csv"
        frame = pd.DataFrame({"名称": ["甲", "乙"], "值": [1, 2]})
        invoke(
            get_registry(),
            "dataio",
            "SaveCSV",
            {"path": str(written), "encoding": "utf-8-sig"},
            data=frame,
        )
        raw = written.read_bytes()
        text = raw.decode("utf-8-sig")
        back = table("dataio", "LoadCSV", {"path": str(written)})
    check(raw.startswith(b"\xef\xbb\xbf"), f"utf-8-sig 应写出 BOM：{raw[:6]!r}")
    check(text.startswith("名称,"), f"BOM 之外应是正常 UTF-8 文本：{text!r}")
    check(list(back.columns) == ["名称", "值"], f"回读列名不对：{list(back.columns)}")
    check(list(back["名称"]) == ["甲", "乙"], f"回读中文不对：{back['名称'].tolist()}")


def case_save_csv_encoding_default_utf8():
    """默认仍是写无 BOM 的 UTF-8：新增选项不能悄悄改变既有工作流的输出。"""
    entry = get_registry().get_component("dataio", "SaveCSV")
    encoding = entry.config_schema["encoding"]
    choices = {item["value"]: item["label"] for item in encoding["choices"]}
    with tempfile.TemporaryDirectory(prefix="engine_dataio_test_") as tmp:
        written = Path(tmp) / "plain.csv"
        invoke(
            get_registry(),
            "dataio",
            "SaveCSV",
            {"path": str(written)},
            data=pd.DataFrame({"x": [1]}),
        )
        raw = written.read_bytes()
    check(encoding["default"] == "utf-8", f"默认编码应保持 utf-8：{encoding['default']}")
    check(
        choices.get("utf-8-sig") == "UTF-8（带 BOM，Excel 友好）",
        f"utf-8-sig 的选项 label 不对：{choices.get('utf-8-sig')}",
    )
    check(not raw.startswith(b"\xef\xbb\xbf"), f"默认 utf-8 不该写 BOM：{raw[:6]!r}")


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

    _LABELS = {"mysql": "MySQL", "sqlserver": "SQL Server", "oracle": "Oracle"}

    def __init__(self, cursor, dialect="mysql"):
        self.dialect = dialect
        self.label = self._LABELS[dialect]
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


# ---- 查询的方言只读门 ---------------------------------------------------

def _query_class():
    get_registry()
    from dataio.impl.query import QueryTable

    return QueryTable


def _query_rejects(sql, dialect, *fragments):
    """方言检查应在取游标之前拒绝，返回异常供继续断言。"""
    QueryTable = _query_class()
    db = _FakeDb(_FakeCursor(), dialect)
    exc = expect_raises(
        ValueError, lambda: QueryTable({"sql": sql}).invoke(db), *fragments
    )
    check(db.calls == [], f"方言检查应在取游标之前拒绝，实际调用了：{db.calls}")
    return exc


def _query_accepts(sql, dialect):
    QueryTable = _query_class()
    db = _FakeDb(_FakeCursor(rows=((1,),)), dialect)
    result = QueryTable({"sql": sql}).invoke(db)
    check(
        list(result["table"]["value"]) == [1],
        f"{dialect} 的合法 SQL 被误杀：{sql}",
    )


def case_query_sqlserver_rejects_select_into():
    exc = _query_rejects(
        "SELECT * INTO t2 FROM t1", "sqlserver", "SQL Server", "INTO"
    )
    check("建表" in str(exc), f"应说明 INTO 会建表：{exc}")


def case_query_sqlserver_rejects_side_effects():
    rules = [
        ("SELECT NEXT VALUE FOR seq", "NEXT VALUE FOR"),
        ("SELECT * FROM OPENROWSET('MSOLEDBSQL', 'srv', 'SELECT 1')", "OPENROWSET"),
        ("SELECT * FROM OPENQUERY(srv, 'SELECT 1')", "OPENQUERY"),
        ("SELECT 1 AS bulk", "BULK"),
    ]
    for sql, reason in rules:
        exc = _query_rejects(sql, "sqlserver", "SQL Server", reason)
        check("只读" in str(exc), f"{reason} 的报错应说明只读：{exc}")


def case_query_mysql_rejects_file_read_and_exec_comment():
    _query_rejects("SELECT LOAD_FILE('/etc/passwd')", "mysql", "MySQL", "LOAD_FILE")
    exc = _query_rejects(
        "SELECT 1 /*!50000 UNION SELECT 1 */", "mysql", "MySQL", "/*!"
    )
    check("执行" in str(exc), f"应说明可执行注释会被执行：{exc}")


def case_query_outfile_blocked_for_all_dialects():
    QueryTable = _query_class()
    for sql in (
        "SELECT * INTO OUTFILE '/tmp/a.csv' FROM t",
        "SELECT 1 INTO DUMPFILE '/tmp/a.bin'",
    ):
        expect_raises(
            ValueError,
            lambda sql=sql: QueryTable({"sql": sql}),
            "INTO OUTFILE / INTO DUMPFILE",
        )


def case_query_accepts_legal_sql():
    legal = {
        "mysql": (
            "SELECT 1; -- 注释",
            "SELECT 1; # 注释",
            "SELECT '--不是注释; 也不会多语句' AS value",
            "SELECT '/*!50000 */' AS value",
        ),
        "sqlserver": (
            "SELECT 1; -- 注释",
            "SELECT TOP 1 * FROM t WHERE name = '--x'",
        ),
        "oracle": (
            "SELECT 1; -- 注释",
            "SELECT * FROM t WHERE name = '--x'",
        ),
    }
    for dialect, statements in legal.items():
        for sql in statements:
            _query_accepts(sql, dialect)


def case_query_mysql_dash_needs_whitespace():
    exc = _query_rejects("SELECT 1--; DELETE FROM t", "mysql", "MySQL", "分号")
    check("单条查询" in str(exc), f"应报多语句：{exc}")


def case_query_removes_cursor_timeout_branch():
    """查询超时改由连接层设置，查询组件不该再碰游标的 timeout。"""
    QueryTable = _query_class()
    cursor = _FakeCursor()
    cursor.timeout = 99
    QueryTable({"sql": "SELECT 1"}).invoke(_FakeDb(cursor))
    check(cursor.timeout == 99, "查询层不该再设置游标 timeout（改由连接层负责）")


# ---- 连接层的查询超时 ---------------------------------------------------

_SQLSERVER_CONFIG = {
    "host": "db.example",
    "port": 1433,
    "database": "demo",
    "driver": "ODBC Driver 17 for SQL Server",
    "encrypt": "no",
    "trust_certificate": False,
    "user": "sa",
    "password": "secret",
    "timeout": 7,
}

_MYSQL_CONFIG = {
    "host": "db.example",
    "port": 3306,
    "database": "demo",
    "charset": "utf8mb4",
    "user": "reader",
    "password": "secret",
    "timeout": 9,
}

_ORACLE_CONFIG = {
    "host": "db.example",
    "port": 1521,
    "service": "ORCL",
    "user": "reader",
    "password": "secret",
    "timeout": 11,
}


def _with_fake_module(name, module, fn):
    """临时把驱动模块换成假对象，调用结束原样还原。"""
    saved = sys.modules.get(name)
    sys.modules[name] = module
    try:
        return fn()
    finally:
        if saved is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = saved


def case_sqlserver_sets_query_timeout():
    """pyodbc 的 connect(timeout=) 只管登录，查询超时必须设到 Connection.timeout。"""
    get_registry()
    from dataio.impl.connection import ConnectSQLServer

    recorded = {}

    class _FakeConnection:
        timeout = None

    class _FakePyodbc:
        @staticmethod
        def drivers():
            return ["ODBC Driver 17 for SQL Server"]

        @staticmethod
        def connect(connection_string, timeout):
            recorded["connection_string"] = connection_string
            recorded["login_timeout"] = timeout
            return _FakeConnection()

    raw = _with_fake_module(
        "pyodbc", _FakePyodbc, lambda: ConnectSQLServer(_SQLSERVER_CONFIG)._open()
    )
    check(recorded["login_timeout"] == 7, f"登录超时应仍是 7 秒：{recorded}")
    check(
        "SERVER=db.example,1433" in recorded["connection_string"],
        f"连接串不对：{recorded['connection_string']}",
    )
    check(raw.timeout == 7, f"建连后应设置查询超时 7 秒，实际 {raw.timeout!r}")


def case_mysql_keeps_driver_timeouts():
    """MySQL 的查询超时走驱动的 read_timeout，不该被套上 pyodbc 的 query timeout。"""
    get_registry()
    from dataio.impl.connection import ConnectMySQL

    recorded = {}

    class _FakeCursor:
        def execute(self, sql):
            recorded["session_sql"] = sql

        def close(self):
            recorded["cursor_closed"] = True

    class _FakeRaw:
        def cursor(self):
            return _FakeCursor()

        def close(self):
            raise AssertionError("只读会话设置成功时不该关闭连接")

    class _FakePymysql:
        @staticmethod
        def connect(**kwargs):
            recorded.update(kwargs)
            return _FakeRaw()

    raw = _with_fake_module(
        "pymysql", _FakePymysql, lambda: ConnectMySQL(_MYSQL_CONFIG)._open()
    )
    check(recorded["read_timeout"] == 9, f"MySQL 查询超时用 read_timeout：{recorded}")
    check(recorded["connect_timeout"] == 9, f"MySQL 登录超时用 connect_timeout：{recorded}")
    check(
        recorded["session_sql"] == "SET SESSION TRANSACTION READ ONLY",
        f"应设置只读会话：{recorded.get('session_sql')}",
    )
    check(not hasattr(raw, "timeout"), "MySQL 连接不该被设置 pyodbc 的 timeout 属性")


def case_oracle_keeps_call_timeout():
    """Oracle 的查询超时是毫秒级的 call_timeout，本次改动不能碰它。"""
    get_registry()
    from dataio.impl.connection import ConnectOracle

    recorded = {}

    class _FakeRaw:
        pass

    class _FakeOracle:
        class defaults:
            fetch_lobs = True

        @staticmethod
        def connect(**kwargs):
            recorded.update(kwargs)
            return _FakeRaw()

    with env_guard():
        os.environ.pop("ORACLE_CLIENT_LIB", None)
        raw = _with_fake_module(
            "oracledb", _FakeOracle, lambda: ConnectOracle(_ORACLE_CONFIG)._open()
        )
    check(recorded["tcp_connect_timeout"] == 11, f"Oracle 登录超时不对：{recorded}")
    check(raw.call_timeout == 11000, f"Oracle 查询超时应为毫秒：{raw.call_timeout!r}")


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
    ("LoadCSV 0 字节文件报「CSV 文件为空」", case_load_csv_empty_file),
    ("LoadCSV 只有表头的空表正常读出", case_load_csv_header_only),
    ("LoadExcel 默认读第一个 sheet", case_load_excel_default_sheet),
    ("LoadExcel 指定 sheet", case_load_excel_named_sheet),
    ("LoadExcel 拒绝旧版 .xls 并提示另存 xlsx", case_load_excel_rejects_xls),
    ("LoadExcel 工作表不存在时给中文提示", case_load_excel_missing_sheet_friendly),
    ("SaveCSV utf-8-sig 写出 BOM 且中文回读正确", case_save_csv_utf8_sig),
    ("SaveCSV 默认编码仍是 utf-8（无 BOM）", case_save_csv_encoding_default_utf8),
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
    ("SQL Server 拒绝 SELECT ... INTO 建表", case_query_sqlserver_rejects_select_into),
    ("SQL Server 拒绝序列/外部查询/BULK", case_query_sqlserver_rejects_side_effects),
    ("MySQL 拒绝 LOAD_FILE 与 /*! 可执行注释", case_query_mysql_rejects_file_read_and_exec_comment),
    ("三个方言都拒绝 INTO OUTFILE / DUMPFILE", case_query_outfile_blocked_for_all_dialects),
    ("三个方言的合法 SQL 不被误杀", case_query_accepts_legal_sql),
    ("MySQL 的 -- 后没有空白不算注释", case_query_mysql_dash_needs_whitespace),
    ("查询组件不再设置游标 timeout", case_query_removes_cursor_timeout_branch),
    ("SQL Server 建连后设置查询超时", case_sqlserver_sets_query_timeout),
    ("MySQL 仍用驱动 read_timeout，不受影响", case_mysql_keeps_driver_timeouts),
    ("Oracle 仍用 call_timeout，不受影响", case_oracle_keeps_call_timeout),
    ("Oracle 关闭 LOB 惰性读取", case_oracle_fetch_lobs_default),
]


def main():
    return run_cases("dataio", CASES)


if __name__ == "__main__":
    sys.exit(main())
