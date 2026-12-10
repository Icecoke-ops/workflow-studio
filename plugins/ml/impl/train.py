"""训练节点：把一个可训练模型规格训练成可用模型。"""

from iceengine.public import Component, TrainableModel


class TrainModel(Component):
    name = "TrainModel"
    title = "训练模型"
    desc = "把模型规格和训练数据交给算法训练；专家模型等无需训练的模型不要接这个节点"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {
            "model": {
                "types": ["std_1.0@model"],
                "required": True,
                "title": "模型规格",
                "desc": "必须实现 TrainableModel；专家模型可直接接预测节点，不必经过这里",
            },
            "x": {"types": ["std_1.0@array"], "required": True, "title": "特征矩阵"},
            "y": {"types": ["std_1.0@array"], "required": True, "title": "目标向量"},
        }

    @staticmethod
    def output_schema():
        return {"model": {"type": "std_1.0@model", "title": "已训练模型"}}

    def __init__(self, config):
        pass

    def invoke(self, model, x, y):
        if not isinstance(model, TrainableModel):
            raise ValueError(
                f"模型 {type(model).__name__} 不支持训练；"
                "专家模型等已可用的模型请直接接预测节点"
            )
        return {"model": model.fit(x, y)}
