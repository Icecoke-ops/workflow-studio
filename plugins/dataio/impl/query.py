"""查询组件：用数据库连接执行只读查询，结果转成表格。"""

from iceengine.public import Component

_COMMENT_SPACE = " \t\r\n\f\v"
_READ_KEYWORDS = {"SELECT", "WITH"}
_STATEMENT_KEYWORDS = {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "EXEC", "EXECUTE"}
_DIALECT_LABELS = {"mysql": "MySQL", "sqlserver": "SQL Server", "oracle": "Oracle"}


class QueryTable(Component):
    name = "QueryTable"
    title = "查询表"
    desc = (
        "用数据库连接执行单条查询并转成表格；只允许 SELECT/WITH，"
        "三个方言都会在语句层拦截写文件、建表、读服务器文件等非只读用法，"
        "MySQL 与 Oracle 另有数据库级只读保护"
    )

    @staticmethod
    def config_schema():
        return {
            "sql": {
                "type": "string",
                "title": "SQL",
                "desc": "单条 SELECT/WITH 查询，结果列名会成为表格列名",
                "required": True,
            }
        }

    @staticmethod
    def input_schema():
        return {
            "db": {
                "types": ["connection"],
                "required": True,
                "title": "数据库连接",
            }
        }

    @staticmethod
    def output_schema():
        return {"table": {"type": "std_1.0@table", "title": "查询结果"}}

    def __init__(self, config):
        self.sql = config["sql"]
        _check_select(self.sql)

    def invoke(self, db):
        import pandas as pd

        _check_dialect(self.sql, db.dialect)
        try:
            cursor = db.cursor()
        except Exception as exc:
            raise ValueError(f"获取 {db.label} 游标失败：{exc}") from exc
        try:
            # 查询超时由连接层负责：pymysql read_timeout、oracledb call_timeout（毫秒）、
            # pyodbc Connection.timeout（秒）。驱动游标没有 timeout 属性，这里不再设置。
            try:
                db.begin_read_only(cursor)
            except Exception as exc:
                raise ValueError(f"开启 {db.label} 只读事务失败：{exc}") from exc
            try:
                try:
                    result = cursor.execute(self.sql)
                except Exception as exc:
                    raise ValueError(f"查询 {db.label} 失败：{exc}") from exc
                description = cursor.description
                if description is None or result is False:
                    raise ValueError("该语句没有返回结果集")
                try:
                    columns = [item[0] for item in description]
                    rows = cursor.fetchall()
                except Exception as exc:
                    raise ValueError(f"查询 {db.label} 失败：{exc}") from exc
            finally:
                db.end_read_only()
        finally:
            try:
                cursor.close()
            except Exception:
                pass
        if rows and not isinstance(rows[0], tuple):
            rows = [tuple(row) for row in rows]
        if rows and len(rows[0]) != len(columns):
            raise ValueError(
                f"查询结果的列名数量（{len(columns)}）与数据列数（{len(rows[0])}）不一致；"
                "请检查 SQL 或驱动版本"
            )
        duplicates = sorted({name for name in columns if columns.count(name) > 1})
        if duplicates:
            raise ValueError(
                f"查询结果有重复列名：{duplicates}；请在 SQL 里用 AS 起不同别名"
            )
        return {"table": pd.DataFrame(rows, columns=columns)}


def _mysql_dash_comment(sql, index):
    """MySQL 的 ``--`` 只有后跟空白（或已到结尾）才是注释，否则是减号。"""
    after = sql[index + 2:index + 3]
    return after == "" or after in _COMMENT_SPACE


def _scan(sql, dialect="generic"):
    """把 SQL 切成 ``(类别, 文本, 括号深度)``，跳过字符串、标识符引号与注释。

    ``dialect`` 决定注释规则：

    - ``generic``：构造期的宽松检查，``--`` 与 ``#`` 都当行注释；
    - ``mysql``：``--`` 后必须跟空白才算注释，``#`` 是行注释，``/*!`` 可执行
      注释单独切出一个 ``/*!`` 标记（它的内容会在 MySQL 上真正执行）；
    - ``sqlserver`` / ``oracle``：``--`` 是行注释，``#`` 不是注释。
    """
    entries = []
    buffer = []
    depth = 0
    state = "plain"
    index = 0
    length = len(sql)
    mysql = dialect == "mysql"
    hash_comment = dialect in ("generic", "mysql")

    def flush():
        if buffer:
            entries.append(("word", "".join(buffer).upper(), depth))
            buffer.clear()

    while index < length:
        char = sql[index]
        pair = sql[index:index + 2]
        if state == "plain":
            if pair == "--" and (not mysql or _mysql_dash_comment(sql, index)):
                flush()
                state = "line"
                index += 2
                continue
            if hash_comment and char == "#":
                flush()
                state = "line"
                index += 1
                continue
            if pair == "/*":
                flush()
                if mysql and sql.startswith("/*!", index):
                    entries.append(("punct", "/*!", depth))
                state = "block"
                index += 2
                continue
            if char == "'":
                flush()
                state = "single"
            elif char == '"':
                flush()
                state = "double"
            elif char == "`":
                flush()
                state = "backtick"
            elif char == "[":
                flush()
                state = "bracket"
            elif char == "(":
                flush()
                entries.append(("punct", "(", depth))
                depth += 1
            elif char == ")":
                flush()
                depth = max(0, depth - 1)
                entries.append(("punct", ")", depth))
            elif char.isalnum() or char == "_":
                buffer.append(char)
            else:
                flush()
                if not char.isspace():
                    entries.append(("punct", char, depth))
        elif state == "line":
            if char == "\n":
                state = "plain"
        elif state == "block":
            if pair == "*/":
                state = "plain"
                index += 2
                continue
        elif state == "bracket":
            if char == "]":
                if index + 1 < length and sql[index + 1] == "]":
                    index += 2
                    continue
                state = "plain"
        else:
            quote = {"single": "'", "double": '"', "backtick": "`"}[state]
            if char == quote:
                if index + 1 < length and sql[index + 1] == quote:
                    index += 2
                    continue
                state = "plain"
        index += 1
    flush()
    return entries


def _words(tokens, top_level_only=False):
    return [
        text
        for kind, text, depth in tokens
        if kind == "word" and (not top_level_only or depth == 0)
    ]


def _word_pairs(tokens):
    """相邻两个词组成的二元组；中间隔着标点就不算相邻。"""
    return [
        (tokens[index][1], tokens[index + 1][1])
        for index in range(len(tokens) - 1)
        if tokens[index][0] == "word" and tokens[index + 1][0] == "word"
    ]


def _word_triples(tokens):
    """相邻三个词组成的三元组；用于 ``NEXT VALUE FOR`` 这类多词关键字。"""
    return [
        (tokens[index][1], tokens[index + 1][1], tokens[index + 2][1])
        for index in range(len(tokens) - 2)
        if all(tokens[index + offset][0] == "word" for offset in range(3))
    ]


def _has_multiple_statements(tokens):
    """去掉末尾分号后，再在字符串、标识符引号与注释之外看到分号就是多语句。"""
    end = len(tokens)
    while end and tokens[end - 1][0] == "punct" and tokens[end - 1][1] == ";":
        end -= 1
    return any(kind == "punct" and text == ";" for kind, text, _ in tokens[:end])


def _with_main_keyword(tokens):
    """WITH 的 CTE 定义之后、顶层第一条语句的关键字。"""
    words = _words(tokens, top_level_only=True)
    if words and words[0] == "WITH":
        words = words[1:]
    for word in words:
        if word in _STATEMENT_KEYWORDS:
            return word
    return ""


def _has_into_file(tokens):
    pairs = _word_pairs(tokens)
    return ("INTO", "OUTFILE") in pairs or ("INTO", "DUMPFILE") in pairs


def _check_select(sql):
    """构造期的通用检查：只认 SELECT/WITH，且只有一条语句。"""
    tokens = _scan(sql)
    if not tokens or tokens[0][0] != "word" or tokens[0][1] not in _READ_KEYWORDS:
        raise ValueError("只支持 SELECT 查询：SQL 必须以 SELECT 或 WITH 开头")
    if _has_multiple_statements(tokens):
        raise ValueError("只支持单条查询：语句中间不能再出现分号")
    if _has_into_file(tokens):
        raise ValueError("不允许 INTO OUTFILE / INTO DUMPFILE：查询不能写服务器文件")
    if tokens[0][1] == "WITH":
        main = _with_main_keyword(tokens)
        if main != "SELECT":
            raise ValueError(
                f"WITH 查询的 CTE 之后只能是 SELECT，实际是 {main or '无法识别的主语句'}"
            )


def _check_dialect(sql, dialect):
    """按真实方言再查一遍只读边界；报错带方言名与原因。"""
    tokens = _scan(sql, dialect)
    label = _DIALECT_LABELS.get(dialect, dialect or "未知方言")
    if _has_multiple_statements(tokens):
        raise ValueError(f"{label} 只允许单条查询：注释之外不能再出现分号")
    if _has_into_file(tokens):
        raise ValueError(
            f"{label} 只允许只读查询：不允许 INTO OUTFILE / INTO DUMPFILE（会写服务器文件）"
        )
    if dialect == "sqlserver":
        _check_sqlserver(tokens, label)
    elif dialect == "mysql":
        _check_mysql(tokens, label)


def _check_sqlserver(tokens, label):
    words = _words(tokens)
    if any(
        kind == "word" and text == "INTO" and depth == 0
        for kind, text, depth in tokens
    ):
        raise ValueError(
            f"{label} 只允许只读查询：不允许顶层 INTO（SELECT ... INTO 会建表）"
        )
    if ("NEXT", "VALUE", "FOR") in _word_triples(tokens):
        raise ValueError(
            f"{label} 只允许只读查询：不允许 NEXT VALUE FOR（会推进序列）"
        )
    for name in ("OPENROWSET", "OPENQUERY"):
        if name in words:
            raise ValueError(
                f"{label} 只允许只读查询：不允许 {name}（会访问外部数据源）"
            )
    if "BULK" in words:
        raise ValueError(f"{label} 只允许只读查询：不允许 BULK 操作")


def _check_mysql(tokens, label):
    words = _words(tokens)
    if "LOAD_FILE" in words:
        raise ValueError(
            f"{label} 只允许只读查询：不允许 LOAD_FILE（会读服务器文件）"
        )
    if any(kind == "punct" and text == "/*!" for kind, text, _ in tokens):
        raise ValueError(
            f"{label} 只允许只读查询：不允许 /*! 可执行注释（内容会被真正执行）"
        )
