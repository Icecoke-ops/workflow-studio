"""蚁群算法：把连续参数离散成候选层，用信息素概率构造解。"""

import math

from search.impl.base import _SearchBase, common_config_schema
from search.impl.space import levels


class AntColonySearch(_SearchBase):
    name = "AntColonySearch"
    title = "蚁群算法搜索"
    desc = "把数值参数离散成候选层，用信息素引导蚂蚁选择；适合组合/离散参数"

    @staticmethod
    def config_schema():
        return {
            **common_config_schema(),
            "ants": {
                "type": "integer",
                "title": "蚂蚁数量",
                "default": 20,
                "min": 2,
            },
            "iterations": {
                "type": "integer",
                "title": "迭代次数",
                "default": 20,
                "min": 1,
            },
            "bins": {
                "type": "integer",
                "title": "数值参数候选层数",
                "desc": "连续/整数参数离散成多少层；choice 参数不受影响",
                "default": 12,
                "min": 3,
            },
            "evaporation": {
                "type": "number",
                "title": "信息素挥发率",
                "default": 0.5,
                "min": 0,
                "max": 1,
                "step": 0.05,
            },
            "pheromone_weight": {
                "type": "number",
                "title": "信息素权重",
                "desc": "越大越集中到历史高分路径",
                "default": 1.0,
                "min": 0.1,
                "max": 5,
                "step": 0.1,
            },
            "deposit": {
                "type": "number",
                "title": "信息素沉积量",
                "default": 1.0,
                "min": 0.01,
                "max": 10,
                "step": 0.1,
            },
        }

    def search(self):
        ants = int(self.config["ants"])
        iterations = int(self.config["iterations"])
        bins = int(self.config["bins"])
        evaporation = float(self.config["evaporation"])
        weight = float(self.config["pheromone_weight"])
        deposit = float(self.config["deposit"])

        choices = {name: levels(spec, bins) for name, spec in self.space.items()}
        pheromone = {
            name: [1.0 for _ in values] for name, values in choices.items()
        }

        for iteration in range(1, iterations + 1):
            if not self.time_left():
                break
            paths = []
            scores = []
            for _ in range(ants):
                path = {}
                params = {}
                for name, spec in self.space.items():
                    weights = [
                        max(1e-9, value) ** weight
                        for value in pheromone[name]
                    ]
                    index = self._pick(weights)
                    path[name] = index
                    params[name] = choices[name][index]
                paths.append((path, params))
                scores.append(self.evaluate(params))
            self.log(iteration, scores)

            for name in pheromone:
                pheromone[name] = [
                    max(1e-9, value * (1.0 - evaporation))
                    for value in pheromone[name]
                ]
            ranked = sorted(
                range(len(paths)), key=lambda index: scores[index], reverse=True
            )
            total = len(paths)
            for rank, index in enumerate(ranked):
                if not math.isfinite(scores[index]):
                    continue
                gain = deposit * (total - rank) / total
                path = paths[index][0]
                for name, choice in path.items():
                    pheromone[name][choice] += gain

    def _pick(self, weights):
        total = sum(weights)
        if total <= 0:
            return self.rng.randrange(len(weights))
        point = self.rng.random() * total
        running = 0.0
        for index, value in enumerate(weights):
            running += value
            if point <= running:
                return index
        return len(weights) - 1


__all__ = ["AntColonySearch"]
