"""打乱表格行序。"""

from dataset.impl.base import TableIn


class ShuffleTable(TableIn):
    name = "ShuffleTable"
    title = "打乱行序"
    desc = "随机打乱表格的行顺序，随机种子可固定"

    @staticmethod
    def config_schema():
        return {
            "seed": {
                "type": "integer",
                "title": "随机种子",
                "desc": "固定后每次打乱结果一致",
                "default": 0,
                "min": 0,
            }
        }

    @staticmethod
    def output_schema():
        return {"table": {"type": "std_1.0@table", "title": "打乱后的表"}}

    def __init__(self, config):
        self.seed = config["seed"]

    def invoke(self, data):
        return {
            "table": data.sample(frac=1, random_state=self.seed).reset_index(drop=True)
        }
