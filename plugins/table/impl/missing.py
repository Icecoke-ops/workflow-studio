"""缺失值填充与删除。"""

from table.impl.base import TableIn
from table.impl.checks import parse_json_value, require_columns


class FillMissing(TableIn):
    name = "FillMissing"
    title = "填充缺失值"
    desc = "补上空值，统计量在当前表上计算或取自参考表"

    @staticmethod
    def config_schema():
        return {
            "columns": {
                "type": "array",
                "title": "列名",
                "desc": "要处理的列名数组；留空表示全部列",
                "default": [],
            },
            "strategy": {
                "type": "enum",
                "title": "填充方式",
                "desc": "mean/median 只适用于数值列",
                "required": True,
                "choices": [
                    {"value": "mean", "label": "均值"},
                    {"value": "median", "label": "中位数"},
                    {"value": "mode", "label": "众数"},
                    {"value": "constant", "label": "常量"},
                ],
            },
            "value": {
                "type": "string",
                "title": "常量值",
                "desc": '仅 strategy=constant：数字写 0，字符串写 "空" 或直接 空',
            },
        }

    @staticmethod
    def input_schema():
        return {
            "data": {"types": ["std_1.0@table"], "required": True, "title": "数据表"},
            "reference": {
                "types": ["std_1.0@table"],
                "required": False,
                "title": "参考表",
                "desc": "统计量取自这张表；不接时用当前数据算，测试集会参与统计，"
                "建模请把训练集接进来",
            },
        }

    def __init__(self, config):
        self.columns = config["columns"]
        self.strategy = config["strategy"]
        text = config.get("value")
        self.value = None if text is None else parse_json_value(text)

    def invoke(self, data, reference=None):
        import pandas as pd

        targets = self.columns or list(data.columns)
        require_columns(data, targets)
        if self.strategy == "constant" and (
            self.value is None or isinstance(self.value, (dict, list))
        ):
            raise ValueError("strategy=constant 需要用 value 给出标量")
        source = data if reference is None else reference
        if self.strategy != "constant" and reference is not None:
            missing = [column for column in targets if column not in source.columns]
            if missing:
                raise ValueError(
                    f"参考表缺少列：{missing}（参考表可用：{list(source.columns)}）"
                )
        result = data.copy()
        for column in targets:
            filled = result[column]
            if self.strategy == "constant":
                try:
                    result[column] = filled.fillna(self.value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"列 {column} 的填充值 {self.value!r} 与列类型 {filled.dtype} "
                        f"不兼容，无法用 constant 填充：{exc}"
                    ) from exc
                continue
            stats = source[column]
            if self.strategy in ("mean", "median"):
                if not pd.api.types.is_numeric_dtype(filled):
                    raise ValueError(
                        f"数据列 {column} 不是数值列，不能用 {self.strategy} 填充"
                    )
                if reference is not None and not pd.api.types.is_numeric_dtype(stats):
                    raise ValueError(
                        f"参考表列 {column} 不是数值列，不能用 {self.strategy} 填充"
                    )
            if self.strategy == "mean":
                fill = stats.mean()
            elif self.strategy == "median":
                fill = stats.median()
            else:
                modes = stats.mode(dropna=True)
                if modes.empty:
                    raise ValueError(_no_stat_message(column, reference, "mode"))
                fill = modes.iloc[0]
            if self.strategy in ("mean", "median") and pd.isna(fill):
                raise ValueError(_no_stat_message(column, reference, self.strategy))
            # nullable 整型存不下 2.5 这类统计量：先升到 Float64 再填，
            # 否则 pandas 抛 "Invalid value '2.5' for dtype 'Int64'"。
            if (
                self.strategy in ("mean", "median")
                and pd.api.types.is_integer_dtype(filled)
                and not pd.isna(fill)
                and not float(fill).is_integer()
            ):
                filled = filled.astype("Float64")
            result[column] = filled.fillna(fill)
        return {"table": result}


def _no_stat_message(column, reference, strategy):
    """统计量算不出来时点名是哪一侧的列是空的，别让 fillna(NaN) 静默放过。"""
    side = "数据列" if reference is None else "参考表列"
    if strategy == "mode":
        return f"{side} {column} 没有有效值，取不到众数（mode），无法填充"
    return f"{side} {column} 没有有效值，算不出 {strategy}，无法填充"


class DropMissing(TableIn):
    name = "DropMissing"
    title = "删除缺失行"
    desc = "删掉含空值的行，可按全部列或任一列判断"

    @staticmethod
    def config_schema():
        return {
            "columns": {
                "type": "array",
                "title": "列名",
                "desc": "只在哪些列上判断缺失；留空表示全部列",
                "default": [],
            },
            "how": {
                "type": "enum",
                "title": "判断方式",
                "desc": "any 任一列缺失就删，all 全部列缺失才删",
                "default": "any",
                "choices": [
                    {"value": "any", "label": "任一缺失"},
                    {"value": "all", "label": "全部缺失"},
                ],
            },
        }

    def __init__(self, config):
        self.columns = config["columns"]
        self.how = config["how"]

    def invoke(self, data):
        subset = self.columns or None
        if subset:
            require_columns(data, subset)
        return {"table": data.dropna(subset=subset, how=self.how)}
