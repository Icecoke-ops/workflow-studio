"""启发性参数搜索插件：一个算法一个组件。"""

from search.impl.aco import AntColonySearch
from search.impl.ga import GeneticSearch
from search.impl.pso import ParticleSwarmOptimization
from search.impl.sa import SimulatedAnnealing

PLUGIN_NAME = "search"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "启发式参数搜索"
COMPONENTS = [
    GeneticSearch,
    AntColonySearch,
    SimulatedAnnealing,
    ParticleSwarmOptimization,
]
