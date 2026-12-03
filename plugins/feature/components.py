"""feature 插件声明：分类型列编码与数组标准化。"""

from feature.impl.onehot import OneHotEncode
from feature.impl.scale import StandardScale

PLUGIN_NAME = "feature"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "特征"
COMPONENTS = [OneHotEncode, StandardScale]
