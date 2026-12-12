"""表格读写：CSV / JSON / Excel。"""

import zipfile
from pathlib import Path

from iceengine.public import expand_env
from dataio.impl.base import ReadTable, TableIn


def _path(desc):
    return {"type": "string", "title": "文件路径", "desc": desc, "required": True}


def _fail_write(path, exc):
    raise ValueError(f"写入失败：{path}：{exc}") from exc


def _ensure_parent(path):
    """写入前建好父目录：${workspace}/models/x.csv 这类子目录没人预建。"""
    parent = Path(path).parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        blocked = getattr(exc, "filename", None) or parent
        reason = getattr(exc, "strerror", None) or exc
        raise ValueError(f"创建父目录失败：{parent}（{blocked}：{reason}）") from exc


def _write_sheet(path, data, sheet, index):
    """写一个工作表；目标已是工作簿时只替换同名 sheet，别把别的工作表整本冲掉。"""
    import pandas as pd

    target = Path(path)
    if target.is_file():
        if not zipfile.is_zipfile(target):
            raise ValueError("目标不是有效的 xlsx 工作簿，无法只替换工作表")
        with pd.ExcelWriter(
            target, engine="openpyxl", mode="a", if_sheet_exists="replace"
        ) as writer:
            data.to_excel(writer, sheet_name=sheet, index=index)
        return
    data.to_excel(target, sheet_name=sheet, index=index)


class LoadCSV(ReadTable):
    name = "LoadCSV"
    title = "读取 CSV"
    desc = "读取 CSV 文件并转成表格，可切换编码"

    @staticmethod
    def config_schema():
        return {
            "path": _path("绝对路径优先；也可写相对路径，按进程工作目录解析，支持 ${变量}"),
            "encoding": {
                "type": "enum",
                "title": "编码",
                "desc": "Windows 上中文 CSV 常是 GBK，读出来乱码就换这个",
                "default": "utf-8",
                "choices": [
                    {"value": "utf-8", "label": "UTF-8"},
                    {"value": "gbk", "label": "GBK"},
                ],
            },
            "sep": {
                "type": "string",
                "title": "分隔符",
                "desc": "默认逗号",
                "default": ",",
            },
            "header": {
                "type": "boolean",
                "title": "首行为表头",
                "desc": "关闭时列名是 0、1、2…",
                "default": True,
            },
        }

    def __init__(self, config):
        self.path = expand_env(config["path"])
        self.encoding = config["encoding"]
        self.sep = config["sep"]
        self.header = config["header"]

    def invoke(self):
        import pandas as pd

        try:
            frame = pd.read_csv(
                self.path,
                encoding=self.encoding,
                sep=self.sep,
                header=0 if self.header else None,
            )
        except pd.errors.EmptyDataError as exc:
            # 0 字节 / 整份没有列：pandas 原文 "No columns to parse from file" 看不懂。
            # 只有表头没有数据的表仍能正常读出，不会走到这里。
            raise ValueError(f"CSV 文件为空：{self.path}") from exc
        return {"table": frame}


class LoadJSON(ReadTable):
    name = "LoadJSON"
    title = "读取 JSON"
    desc = "读取 JSON 文件并把每条记录转成表格行"

    @staticmethod
    def config_schema():
        return {
            "path": _path("绝对路径优先；也可写相对路径，支持 ${变量}"),
        }

    def __init__(self, config):
        self.path = expand_env(config["path"])

    def invoke(self):
        import pandas as pd

        return {"table": pd.read_json(self.path, orient="records")}


class LoadExcel(ReadTable):
    name = "LoadExcel"
    title = "读取 Excel"
    desc = "读取 Excel 工作簿（.xlsx/.xlsm）里的一张工作表并转成表格"

    @staticmethod
    def config_schema():
        return {
            "path": _path("绝对路径优先；也可写相对路径，支持 ${变量}"),
            "sheet": {
                "type": "string",
                "title": "工作表",
                "desc": "留空读第一个工作表",
                "default": "",
            },
            "header": {
                "type": "boolean",
                "title": "首行为表头",
                "desc": "关闭时列名是 0、1、2…",
                "default": True,
            },
        }

    def __init__(self, config):
        self.path = expand_env(config["path"])
        self.sheet = config["sheet"]
        self.header = config["header"]

    def invoke(self):
        import pandas as pd

        if Path(self.path).suffix.lower() == ".xls":
            # 旧版 .xls 要靠 xlrd，装了也没有友好提示；直接让用户另存为 xlsx。
            raise ValueError(
                "不支持旧版 .xls 工作簿：只支持 .xlsx/.xlsm，"
                "请用 Excel 另存为 xlsx 后再读取"
            )
        try:
            frame = pd.read_excel(
                self.path,
                sheet_name=self.sheet or 0,
                header=0 if self.header else None,
            )
        except ValueError as exc:
            # 工作表名写错时 pandas 只给英文 "Worksheet named 'X' not found"。
            message = str(exc).lower()
            if self.sheet and "not found" in message and "sheet" in message:
                raise ValueError(
                    f"工作表「{self.sheet}」不存在，请检查工作表名是否与工作簿一致"
                ) from exc
            raise
        return {"table": frame}


class SaveCSV(TableIn):
    name = "SaveCSV"
    title = "保存 CSV"
    desc = "把表格写成 CSV 文件，可切换编码"

    @staticmethod
    def config_schema():
        return {
            "path": _path("绝对路径优先；也可写相对路径，支持 ${变量}"),
            "encoding": {
                "type": "enum",
                "title": "编码",
                "desc": "Excel 直接打开要中文不乱码，选 UTF-8（带 BOM）或 GBK；供给程序读时用 UTF-8",
                "default": "utf-8",
                "choices": [
                    {"value": "utf-8", "label": "UTF-8"},
                    {"value": "utf-8-sig", "label": "UTF-8（带 BOM，Excel 友好）"},
                    {"value": "gbk", "label": "GBK"},
                ],
            },
            "index": {
                "type": "boolean",
                "title": "写入行号",
                "desc": "是否把行索引也写成一列",
                "default": False,
            },
        }

    def __init__(self, config):
        self.path = expand_env(config["path"])
        self.encoding = config["encoding"]
        self.index = config["index"]

    def invoke(self, data):
        _ensure_parent(self.path)
        try:
            data.to_csv(self.path, encoding=self.encoding, index=self.index)
        except (OSError, UnicodeError) as exc:
            _fail_write(self.path, exc)
        return {}


class SaveExcel(TableIn):
    name = "SaveExcel"
    title = "保存 Excel"
    desc = "把表格写成 Excel 工作表，可指定表名；同名工作表会被替换，其他工作表保留"

    @staticmethod
    def config_schema():
        return {
            "path": _path("绝对路径优先；也可写相对路径，支持 ${变量}；需 .xlsx 后缀"),
            "sheet": {
                "type": "string",
                "title": "工作表名",
                "desc": "写入的工作表名称；文件里已有同名表时替换它，其他表不动",
                "default": "Sheet1",
            },
            "index": {
                "type": "boolean",
                "title": "写入行号",
                "desc": "是否把行索引也写成一列",
                "default": False,
            },
        }

    def __init__(self, config):
        self.path = expand_env(config["path"])
        self.sheet = config["sheet"]
        self.index = config["index"]

    def invoke(self, data):
        _ensure_parent(self.path)
        try:
            _write_sheet(self.path, data, self.sheet, self.index)
        except (OSError, UnicodeError, ValueError) as exc:
            _fail_write(self.path, exc)
        return {}
