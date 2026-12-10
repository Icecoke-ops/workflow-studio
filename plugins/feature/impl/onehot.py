"""独热编码：把分类型列展开成 0/1 列。"""

from iceengine.public import Component


class OneHotEncode(Component):
    name = "OneHotEncode"
    title = "独热编码"
    desc = "把分类型列展开成 0/1 列，空值行保持全 0"

    @staticmethod
    def config_schema():
        return {
            "columns": {
                "type": "array",
                "title": "编码列",
                "desc": "要编码的列名数组",
                "required": True,
                "min": 1,
            },
            "max_values": {
                "type": "integer",
                "title": "最大唯一值数",
                "desc": "单列唯一值超过这个数量就报错，避免一次炸出过多列",
                "default": 20,
                "min": 1,
            },
            "keep_original": {
                "type": "boolean",
                "title": "保留原列",
                "desc": "勾选后原列保留，编码列追加在后面",
                "default": False,
            },
        }

    @staticmethod
    def input_schema():
        return {"data": {"types": ["std_1.0@table"], "required": True, "title": "数据表"}}

    @staticmethod
    def output_schema():
        return {"table": {"type": "std_1.0@table", "title": "编码后的表"}}

    def __init__(self, config):
        self.columns = list(config["columns"])
        self.max_values = config["max_values"]
        self.keep_original = config["keep_original"]
        duplicates = sorted({c for c in self.columns if self.columns.count(c) > 1})
        if duplicates:
            raise ValueError(f"columns 里有重复列名：{duplicates}")

    def invoke(self, data):
        missing = [column for column in self.columns if column not in data.columns]
        if missing:
            raise ValueError(f"列不存在：{missing}（可用：{list(data.columns)}）")
        result = data.copy()
        existing = set(result.columns)
        generated = set()
        for column in self.columns:
            series = data[column]
            values = list(series.dropna().unique())
            if not values:
                raise ValueError(f"列 {column} 没有可编码的值（全是空值）")
            if len(values) > self.max_values:
                raise ValueError(
                    f"列 {column} 有 {len(values)} 个唯一值，超过上限 {self.max_values}；"
                    "请调大上限或换一种编码方式"
                )
            for value in values:
                name = f"{column}_{value}"
                if name in generated:
                    raise ValueError(
                        f"两个不同取值拼出了同一列名：{name}；请先给该列改名"
                    )
                if name in existing:
                    raise ValueError(
                        f"编码后的列名 {name} 与表里已有列冲突；请先给原列改名"
                    )
                generated.add(name)
                existing.add(name)
                # nullable dtype（Int64 / boolean）比较会留下 NA，直接 astype("int8")
                # 会抛 "cannot convert NA to integer"；空值行按契约保持全 0。
                result[name] = (series == value).fillna(False).astype("int8")
        if not self.keep_original:
            result = result.drop(columns=self.columns)
        return {"table": result}
