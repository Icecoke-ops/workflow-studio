"""dataset 插件声明：训练/测试切分、特征拆分与行序打乱。"""

from dataset.impl.shuffle import ShuffleTable
from dataset.impl.split import SplitTable, SplitXY

PLUGIN_NAME = "dataset"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "数据集处理"
COMPONENTS = [SplitTable, SplitXY, ShuffleTable]
