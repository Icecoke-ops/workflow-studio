"""数据集切分：训练/测试切分与特征/目标拆分。"""

from dataset.impl.base import TableIn
from engine.api import Component
from engine.stdtypes import check_array


class SplitTable(Component):
    name = "SplitTable"
    title = "切分训练/测试"
    desc = "按同一组行拆分特征和目标数组，输出训练与测试四份"

    @staticmethod
    def config_schema():
        return {
            "test_size": {
                "type": "number",
                "title": "测试集比例",
                "desc": "大于 0、小于 1，例如 0.2 表示 20% 给测试集",
                "default": 0.2,
                "min": 0.01,
                "max": 0.99,
                "step": 0.01,
            },
            "seed": {
                "type": "integer",
                "title": "随机种子",
                "desc": "固定后每次切分结果一致",
                "default": 0,
                "min": 0,
            },
        }

    @staticmethod
    def input_schema():
        return {
            "x": {"types": ["std_1.0@array"], "required": True, "title": "特征矩阵"},
            "y": {"types": ["std_1.0@array"], "required": True, "title": "目标矩阵"},
        }

    @staticmethod
    def output_schema():
        return {
            "x_train": {"type": "std_1.0@array", "title": "训练特征"},
            "x_test": {"type": "std_1.0@array", "title": "测试特征"},
            "y_train": {"type": "std_1.0@array", "title": "训练目标"},
            "y_test": {"type": "std_1.0@array", "title": "测试目标"},
        }

    def __init__(self, config):
        self.test_size = config["test_size"]
        self.seed = config["seed"]
        if not 0 < self.test_size < 1:
            raise ValueError(f"test_size 必须在 (0, 1) 之间，实际 {self.test_size}")

    def invoke(self, x, y):
        import numpy as np

        check_array(x)
        check_array(y)
        total = x.shape[0]
        if y.shape[0] != total:
            raise ValueError(f"行数不一致：x {total} 行，y {y.shape[0]} 行")
        if total < 2:
            raise ValueError(f"数据只有 {total} 行，无法切分")
        positions = np.arange(total)
        np.random.default_rng(self.seed).shuffle(positions)
        n_test = max(1, int(round(total * self.test_size)))
        if n_test >= total:
            raise ValueError(
                f"test_size={self.test_size} 需要 {n_test} 行测试集，"
                "训练集将为空；请调小 test_size"
            )
        train = positions[:-n_test]
        test = positions[-n_test:]
        return {
            "x_train": check_array(x[train]),
            "x_test": check_array(x[test]),
            "y_train": check_array(y[train]),
            "y_test": check_array(y[test]),
        }


class SplitXY(TableIn):
    name = "SplitXY"
    title = "拆分 X / Y"
    desc = "拆出特征矩阵和目标矩阵，两矩阵行序一一对应"

    @staticmethod
    def config_schema():
        return {
            "feature": {
                "type": "array",
                "title": "特征列",
                "desc": "作为 X 的列名数组，按此顺序输出",
                "required": True,
                "min": 1,
            },
            "target": {
                "type": "string",
                "title": "目标列",
                "desc": "作为 Y 的列名",
                "required": True,
            },
        }

    @staticmethod
    def output_schema():
        return {
            "x": {"type": "std_1.0@array", "title": "特征矩阵 X"},
            "y": {"type": "std_1.0@array", "title": "目标矩阵 Y"},
        }
    def __init__(self, config):
        self.feature = list(config["feature"])
        self.target = config["target"]
        duplicates = sorted(
            {column for column in self.feature if self.feature.count(column) > 1}
        )
        if duplicates:
            raise ValueError(f"feature 里有重复列名：{duplicates}")

    def invoke(self, data):
        duplicated = sorted(set(data.columns[data.columns.duplicated()]))
        if duplicated:
            raise ValueError(f"表里有重复列名：{duplicated}；请先改名再拆分")
        missing = [
            column
            for column in self.feature + [self.target]
            if column not in data.columns
        ]
        if missing:
            raise ValueError(f"列不存在：{missing}（可用：{list(data.columns)}）")
        if self.target in self.feature:
            raise ValueError(f"目标列 {self.target} 不能同时出现在特征列里")
        x = data[self.feature].to_numpy()
        y = data[[self.target]].to_numpy()
        return {"x": check_array(x), "y": check_array(y)}

