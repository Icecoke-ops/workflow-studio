"""dataio 插件声明：文件读写与数据库查询。"""

from dataio.impl.connection import ConnectMySQL, ConnectOracle, ConnectSQLServer
from dataio.impl.io import LoadCSV, LoadExcel, LoadJSON, SaveCSV, SaveExcel
from dataio.impl.query import QueryTable

PLUGIN_NAME = "dataio"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "数据源"
COMPONENTS = [
    LoadCSV,
    LoadJSON,
    LoadExcel,
    SaveCSV,
    SaveExcel,
    ConnectOracle,
    ConnectMySQL,
    ConnectSQLServer,
    QueryTable,
]
