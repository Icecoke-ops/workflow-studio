"""粒子群算法：在 [0,1] 归一化空间里更新速度和位置，再解码成参数。"""

from search.impl.base import _SearchBase, common_config_schema
from search.impl.space import (
    base_genome,
    decode_normalized,
    encode_normalized,
    sample_params,
)


class ParticleSwarmOptimization(_SearchBase):
    name = "ParticleSwarmOptimization"
    title = "粒子群搜索"
    desc = "在归一化参数空间里让粒子追随个体最优与全局最优；适合连续参数"

    @staticmethod
    def config_schema():
        return {
            **common_config_schema(),
            "swarm": {
                "type": "integer",
                "title": "粒子数量",
                "default": 20,
                "min": 2,
            },
            "iterations": {
                "type": "integer",
                "title": "迭代次数",
                "default": 20,
                "min": 1,
            },
            "inertia": {
                "type": "number",
                "title": "惯性权重",
                "default": 0.7,
                "min": 0,
                "max": 2,
                "step": 0.05,
            },
            "cognitive": {
                "type": "number",
                "title": "个体学习因子",
                "default": 1.5,
                "min": 0,
                "max": 4,
                "step": 0.1,
            },
            "social": {
                "type": "number",
                "title": "群体学习因子",
                "default": 1.5,
                "min": 0,
                "max": 4,
                "step": 0.1,
            },
            "velocity": {
                "type": "number",
                "title": "最大速度",
                "default": 0.2,
                "min": 0.01,
                "max": 1,
                "step": 0.01,
            },
        }

    def search(self):
        swarm = int(self.config["swarm"])
        iterations = int(self.config["iterations"])
        inertia = float(self.config["inertia"])
        cognitive = float(self.config["cognitive"])
        social = float(self.config["social"])
        limit = float(self.config["velocity"])

        names = list(self.space)
        base = base_genome(self.model, self.space, self.rng)
        positions = [
            [encode_normalized(self.space[name], base[name]) for name in names]
        ]
        while len(positions) < swarm:
            params = sample_params(self.space, self.rng)
            positions.append(
                [encode_normalized(self.space[name], params[name]) for name in names]
            )
        velocities = [
            [self.rng.uniform(-limit, limit) for _ in names] for _ in positions
        ]

        def decode(position):
            return {
                name: decode_normalized(self.space[name], unit)
                for name, unit in zip(names, position)
            }

        scores = [self.evaluate(decode(position)) for position in positions]
        self.log(0, scores)
        personal_best = [list(position) for position in positions]
        personal_score = list(scores)
        global_score = max(scores)
        global_best = list(positions[scores.index(global_score)])

        for iteration in range(1, iterations + 1):
            if not self.time_left():
                break
            for index, position in enumerate(positions):
                for axis in range(len(names)):
                    r1, r2 = self.rng.random(), self.rng.random()
                    velocity = (
                        inertia * velocities[index][axis]
                        + cognitive * r1 * (personal_best[index][axis] - position[axis])
                        + social * r2 * (global_best[axis] - position[axis])
                    )
                    velocities[index][axis] = max(-limit, min(limit, velocity))
                    position[axis] = min(
                        1.0, max(0.0, position[axis] + velocities[index][axis])
                    )
            scores = [self.evaluate(decode(position)) for position in positions]
            for index, score in enumerate(scores):
                if score > personal_score[index]:
                    personal_score[index] = score
                    personal_best[index] = list(positions[index])
                if score > global_score:
                    global_score = score
                    global_best = list(positions[index])
            self.log(iteration, scores)


__all__ = ["ParticleSwarmOptimization"]
