"""遗传算法：锦标赛选择 + 逐基因交叉/变异 + 精英保留。"""

from search.impl.base import _SearchBase, common_config_schema
from search.impl.space import base_genome, mutate_value, sample_params


class GeneticSearch(_SearchBase):
    name = "GeneticSearch"
    title = "遗传算法搜索"
    desc = "用种群、交叉、变异和精英保留搜索模型参数；适合参数较多、非凸的目标"

    @staticmethod
    def config_schema():
        return {
            **common_config_schema(),
            "population": {
                "type": "integer",
                "title": "种群大小",
                "default": 20,
                "min": 2,
            },
            "generations": {
                "type": "integer",
                "title": "迭代代数",
                "default": 20,
                "min": 1,
            },
            "crossover_rate": {
                "type": "number",
                "title": "交叉概率",
                "default": 0.8,
                "min": 0,
                "max": 1,
                "step": 0.05,
            },
            "mutation_rate": {
                "type": "number",
                "title": "变异概率",
                "default": 0.2,
                "min": 0,
                "max": 1,
                "step": 0.05,
            },
            "mutation_scale": {
                "type": "number",
                "title": "变异步长",
                "desc": "相对参数范围的比例",
                "default": 0.2,
                "min": 0.01,
                "max": 2,
                "step": 0.01,
            },
            "elite": {
                "type": "integer",
                "title": "精英保留数",
                "default": 1,
                "min": 0,
            },
        }

    def search(self):
        population = int(self.config["population"])
        generations = int(self.config["generations"])
        crossover_rate = float(self.config["crossover_rate"])
        mutation_rate = float(self.config["mutation_rate"])
        mutation_scale = float(self.config["mutation_scale"])
        elite = min(int(self.config["elite"]), population)

        genomes = [base_genome(self.model, self.space, self.rng)]
        while len(genomes) < population:
            genomes.append(sample_params(self.space, self.rng))
        scores = [self.evaluate(genome) for genome in genomes]
        self.log(0, scores)

        for generation in range(1, generations + 1):
            if not self.time_left():
                break
            order = sorted(range(len(genomes)), key=lambda index: scores[index], reverse=True)
            next_genomes = [dict(genomes[index]) for index in order[:elite]]
            while len(next_genomes) < population:
                left = self._tournament(genomes, scores, 3)
                right = self._tournament(genomes, scores, 3)
                if self.rng.random() < crossover_rate:
                    child = {
                        name: left[name] if self.rng.random() < 0.5 else right[name]
                        for name in self.space
                    }
                else:
                    child = dict(left)
                for name, spec in self.space.items():
                    if self.rng.random() < mutation_rate:
                        child[name] = mutate_value(
                            spec, child[name], self.rng, mutation_scale
                        )
                next_genomes.append(child)
            genomes = next_genomes[:population]
            scores = [self.evaluate(genome) for genome in genomes]
            self.log(generation, scores)

    def _tournament(self, genomes, scores, size):
        best_index = self.rng.randrange(len(genomes))
        for _ in range(size - 1):
            index = self.rng.randrange(len(genomes))
            if scores[index] > scores[best_index]:
                best_index = index
        return genomes[best_index]


__all__ = ["GeneticSearch"]
