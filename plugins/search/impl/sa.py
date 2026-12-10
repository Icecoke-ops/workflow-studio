"""模拟退火：按温度接受更差的邻域解，逐步收敛。"""

import math

from search.impl.base import _SearchBase, common_config_schema
from search.impl.space import base_genome, mutate_value


class SimulatedAnnealing(_SearchBase):
    name = "SimulatedAnnealing"
    title = "模拟退火搜索"
    desc = "从当前最优参数出发做邻域扰动，按温度概率接受更差解；适合连续参数"

    @staticmethod
    def config_schema():
        return {
            **common_config_schema(),
            "iterations": {
                "type": "integer",
                "title": "迭代次数",
                "default": 200,
                "min": 1,
            },
            "initial_temp": {
                "type": "number",
                "title": "初始温度",
                "default": 0.1,
                "min": 0.000001,
                "step": 0.01,
            },
            "cooling": {
                "type": "number",
                "title": "降温系数",
                "desc": "每轮温度乘以它，通常 0.9~0.999",
                "default": 0.995,
                "min": 0.0001,
                "max": 1,
                "step": 0.001,
            },
            "step": {
                "type": "number",
                "title": "邻域步长",
                "desc": "相对参数范围的比例",
                "default": 0.2,
                "min": 0.01,
                "max": 2,
                "step": 0.01,
            },
        }

    def search(self):
        iterations = int(self.config["iterations"])
        temperature = float(self.config["initial_temp"])
        cooling = float(self.config["cooling"])
        step = float(self.config["step"])

        current = base_genome(self.model, self.space, self.rng)
        current_score = self.evaluate(current)
        self.log(0, [current_score, self.best_score])
        names = list(self.space)

        for iteration in range(1, iterations + 1):
            if not self.time_left():
                break
            candidate = dict(current)
            peak = names[self.rng.randrange(len(names))]
            candidate[peak] = mutate_value(
                self.space[peak], candidate[peak], self.rng, step
            )
            candidate_score = self.evaluate(candidate)
            delta = candidate_score - current_score
            if delta >= 0 or self.rng.random() < math.exp(delta / max(temperature, 1e-12)):
                current, current_score = candidate, candidate_score
            temperature = max(temperature * cooling, 1e-9)
            self.log(iteration, [current_score, self.best_score])


__all__ = ["SimulatedAnnealing"]
