"""数组标准化：按列减均值、除标准差。"""

from engine.api import Component
from engine.stdtypes import check_array


class StandardScale(Component):
    name = "StandardScale"
    title = "标准化"
    desc = "把每一列减均值除以标准差，完成标准化"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {"x": {"types": ["std_1.0@array"], "required": True, "title": "特征矩阵"}}

    @staticmethod
    def output_schema():
        return {"x": {"type": "std_1.0@array", "title": "标准化后的矩阵"}}

    def __init__(self, config):
        pass

    def invoke(self, x):
        from sklearn.preprocessing import StandardScaler

        check_array(x)
        return {"x": check_array(StandardScaler().fit_transform(x))}
