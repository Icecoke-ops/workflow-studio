"""查询组件：用数据库连接执行只读查询，结果转成表格。"""

import re

from iceengine.public import Component

_KEYWORD = re.compile(r"[A-Za-z]+")
_READ_KEYWORDS = {"SELECT", "WITH"}
_STATEMENT_KEYWORDS = {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "EXEC", "EXECUTE"}


class QueryTable(Component):
    name = "QueryTable"
    title = "查询表"
    desc = (
        "用数据库连接执行单条查询并转成表格；只允许 SELECT/WITH，"
        "MySQL 与 Oracle 另有数据库级只读保护，SQL Server 仅做语句检查"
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

        try:
            cursor = db.cursor()
        except Exception as exc:
            raise ValueError(f"获取 {db.label} 游标失败：{exc}") from exc
        try:
            if hasattr(cursor, "timeout"):
                cursor.timeout = db.timeout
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


def _strip_leading(sql):
    """去掉前导空白与注释，拿到第一条语句的关键字。"""
    text = sql.lstrip()
    while True:
        if text.startswith("--"):
            newline = text.find("\n")
            if newline < 0:
                return ""
            text = text[newline + 1:].lstrip()
        elif text.startswith("/*"):
            end = text.find("*/")
            if end < 0:
                return ""
            text = text[end + 2:].lstrip()
        else:
            return text


def _check_select(sql):
    text = _strip_leading(sql)
    match = _KEYWORD.match(text)
    keyword = match.group(0).upper() if match else ""
    if keyword not in _READ_KEYWORDS:
        raise ValueError("只支持 SELECT 查询：SQL 必须以 SELECT 或 WITH 开头")
    if _has_multiple_statements(sql):
        raise ValueError("只支持单条查询：语句中间不能再出现分号")
    if _has_into_file(sql):
        raise ValueError("不允许 INTO OUTFILE / INTO DUMPFILE：查询不能写服务器文件")
    if keyword == "WITH":
        main = _with_main_keyword(sql)
        if main != "SELECT":
            raise ValueError(
                f"WITH 查询的 CTE 之后只能是 SELECT，实际是 {main or '无法识别的主语句'}"
            )


def _with_main_keyword(sql):
    """WITH 的 CTE 定义之后、顶层第一条语句的关键字。"""
    words = _words(sql, top_level_only=True)
    if words and words[0] == "WITH":
        words = words[1:]
    for word in words:
        if word in _STATEMENT_KEYWORDS:
            return word
    return ""


def _has_into_file(sql):
    words = _words(sql)
    return any(
        left == "INTO" and right in ("OUTFILE", "DUMPFILE")
        for left, right in zip(words, words[1:])
    )


def _words(sql, top_level_only=False):
    """按词切分 SQL，跳过字符串、标识符引号与注释，并记录括号深度。"""
    entries = []
    buffer = []
    depth = 0
    state = "plain"
    index = 0
    length = len(sql)

    def flush():
        if buffer:
            entries.append(("".join(buffer).upper(), depth))
            buffer.clear()

    while index < length:
        char = sql[index]
        pair = sql[index:index + 2]
        if state == "plain":
            if pair == "--":
                flush()
                state = "line"
                index += 2
                continue
            if pair == "/*":
                flush()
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
                depth += 1
            elif char == ")":
                flush()
                depth = max(0, depth - 1)
            elif char.isalnum() or char == "_":
                buffer.append(char)
            else:
                flush()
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
    if top_level_only:
        return [word for word, level in entries if level == 0]
    return [word for word, level in entries]


def _has_multiple_statements(sql):
    """去掉末尾分号后，再在字符串、标识符引号与注释之外看到分号就是多语句。"""
    text = sql.rstrip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    state = "plain"
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        pair = text[index:index + 2]
        if state == "plain":
            if pair == "--":
                state = "line"
                index += 2
                continue
            if pair == "/*":
                state = "block"
                index += 2
                continue
            if char == "'":
                state = "single"
            elif char == '"':
                state = "double"
            elif char == "`":
                state = "backtick"
            elif char == "[":
                state = "bracket"
            elif char == ";":
                return True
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
                if index + 1 < length and text[index + 1] == "]":
                    index += 2
                    continue
                state = "plain"
        else:
            quote = {"single": "'", "double": '"', "backtick": "`"}[state]
            if char == quote:
                if index + 1 < length and text[index + 1] == quote:
                    index += 2
                    continue
                state = "plain"
        index += 1
    return False
