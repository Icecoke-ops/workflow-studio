# 插件：目录结构、最小可跑骨架、安装路径

> **读这份文件的时机**：要写/改插件、要装第三方插件、要查引擎自带插件与组件（第 6 节速查）、或 `/api/project` 的 `skipped` 里有条目不知道为什么时。只用现成插件组工作流的话，读 `flows.md` 就够，插件细节看第 6 节。

---

## 1. 插件 = 插件根下的一个子目录

这里只讲操作需要的部分；与真实加载报错冲突时，以报错为准。

- 插件根有三个来源：引擎自带 `plugins/`（全局）、项目内相对路径 `plugins/`（项目级，`project.py info --project ID` 看计数）、CLI `-p` 指定的目录。
- 只有**含 `components.py` 的子目录**才是插件；目录名必须等于 `PLUGIN_NAME`。
- 每个含 `.py` 的目录都必须有 `__init__.py`（包括插件目录本身；空文件即可）。
- 插件根下的**文件**（含 `*.zip`）不参与扫描；zip 不是加载格式——项目插件按第 4 节用 `file.py` 把文件逐个写进去。
- 插件名不能与标准库/已安装模块同名，`std` 是保留名；这两类在加载前就被拦住。
- 跨根同名插件是**硬错误**（`插件名重复：…`）；没有 `components.py` 或加载失败的插件只进 `skipped`，不报错。

目录示例：

```text
plugins/
└─ demo/
   ├─ __init__.py        # 必须，可以是空文件
   ├─ components.py      # 必须，只放声明
   └─ requirements.txt   # 可选，一行一个依赖
```

---

## 2. components.py：四个常量 + 组件类

四个常量在加载期校验：

| 常量 | 规则 |
|---|---|
| `PLUGIN_NAME` | 必须等于目录名，`[A-Za-z][A-Za-z0-9_]*` |
| `PLUGIN_VERSION` | 形如 `1.0`（`\d+\.\d+`） |
| `PLUGIN_TITLE` | 字符串；空串或省略时回退为插件名 |
| `COMPONENTS` | 非空列表，元素是组件类 |

组件类契约（`iceengine/public.py`，少实现抽象方法在加载期就报错）：

- 继承 `iceengine.public.Component`；`name` 是合法标识符且本插件内唯一，`title` / `desc` 必须是字符串。
- 实现三个 static 方法 `config_schema()` / `input_schema()` / `output_schema()`，以及 `__init__(self, config)`、`invoke(self, **inputs)`；`close()` 可选。
- `config` 进 `__init__` 前已按 schema 校验并补齐默认值。
- `invoke` 必须返回 `dict`，键集合必须与 `output_schema()` **完全相等**；多一个少一个都报「返回端口不匹配」。
- 只依赖 `iceengine.public` 的公共接口（`Component`、`PredictorModel`、`expand_env`、`check_array`）；`iceengine.loader` / `iceengine.registry` 这类内部模块没有契约保证。
- 可选 `types.py`：`TYPES = {"短类型名": "说明"}`，声明本插件的自定义类型。

最小可跑骨架（真跑验证过；用 `file.py write` 在项目里写入 `plugins/demo/` 这两个文件，下一次 `flow.py validate` / `run` 就能用 `demo.Echo`；要看 `plugin.py list` 的 schema，restart 后可见）：

```python
# plugins/demo/components.py
from iceengine.public import Component

PLUGIN_NAME = "demo"
PLUGIN_VERSION = "1.0"
PLUGIN_TITLE = "演示插件"


class Echo(Component):
    name = "Echo"
    title = "回显"
    desc = "测试用，无输入输出"

    @staticmethod
    def config_schema():
        return {}

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {}

    def __init__(self, config):
        self.config = config

    def invoke(self, **inputs):
        return {}


COMPONENTS = [Echo]
```

`config_schema` / `input_schema` / `output_schema` 的形状与类型标识见 `flows.md` 第 3、4 节。

---

## 3. requirements.txt

可选，一行一个依赖。引擎只检查**是否已安装**；写了版本约束（如 `pandas>=2.0`）只在 stderr 提示「只检查是否安装，不校验版本」，不会因此拦住加载。缺依赖时：Studio 宽容模式进 `skipped`，CLI 严格模式直接报错退出。

---

## 4. 安装：项目插件走接口，全局插件只能由用户/宿主装

- **项目插件**（项目内相对路径 `plugins/<PLUGIN_NAME>/`）是项目内文件，装、改、删、改名全部用 `scripts/file.py`（命令都带 `--project ID`）：`mkdir` 建插件目录，`write` 逐个写 `__init__.py` / `components.py` / 可选的 `requirements.txt`，`rename` 改名；删插件要先 `delete` 删掉目录里的文件（`delete` 只删文件或空目录），再删目录。**不要**用本地文件工具或自己写脚本直接操作磁盘——插件代码也是项目内文件。
- 写完、改完**不用** restart：下一次 `flow.py validate` / `run` 会起新进程、从磁盘重扫插件根，新组件直接可用。`plugin.py list`、`project.py info`、前端配置表单看的是项目服务启动时的快照，要更新才 restart。
- **全局插件**（引擎自带 `plugins/`）是引擎侧安装目录，脚本没有对应接口：只能由**用户/宿主**手工安装，智能体**不要**试图用接口或本地工具去改它。用户装好后，下一次 `validate` / `run` 的子进程会重扫全局根；要看快照再 restart。
- 验证：先直接跑一次 `flow.py validate`，新组件能用即装好；`plugin.py list`、`project.py info` 的计数是启动快照，restart 后才出现（`health.plugins = global + project + 1`，`std` 不计入）。

---

## 5. 坏插件怎么定位

`GET /api/project` 的 `skipped` 里每条是 `{"file", "path", "reason", "source": "global"|"project"}`，`reason` 就是失败原因，例如：

```json
{"file": "badsub", "path": "D:\\work\\demo\\plugins\\badsub", "reason": "badsub: 没有 components.py，不当作插件", "source": "project"}
{"file": "broken", "path": "D:\\work\\demo\\plugins\\broken", "reason": "broken: 导入 broken.components 失败：No module named 'module_that_does_not_exist_zzz'", "source": "project"}
```

`path` 是服务端解析出的**宿主机绝对路径**，只给宿主/前端排障用；`scripts/project.py info` 的输出**不含** `path`，只留 `file` / `reason` / `source`——用目录名 + `source`（项目还是全局）定位就够了。

修好或删掉项目插件目录（经 `scripts/file.py`）后，下一次 `validate` / `run` 即重新加载；`project.py info` 的 `skipped` 要 restart 才更新。全局侧的坏目录由用户/宿主处理。CLI（`python -m iceengine plugins`）是严格模式，坏插件会直接报错退出，适合离线排查。

---

## 6. 引擎自带插件与组件速查（1.0）

7 个目录插件 + 内置 `std`，共 39 个组件。这里只给选型需要的名字、端口与关键参数，**权威仍是 `GET /api/plugins`**；拿不准就查它。

| 插件 | 标题 | 组件数 | 自有类型 |
|---|---|---|---|
| `dataio` | 数据源 | 9 | `dataio_1.0@connection` |
| `table` | 数据处理 | 11 | — |
| `dataset` | 数据集处理 | 3 | — |
| `feature` | 特征 | 2 | — |
| `ml` | 机器学习回归 | 9 | — |
| `eval` | 评估 | 1 | — |
| `search` | 启发式参数搜索 | 4 | — |
| `std` | 标准类型（引擎内置） | 0 | 6 个标准类型：`table` / `array` / `number` / `string` / `boolean` / `model` |

`search` 的 4 个组件是 `GeneticSearch` / `AntColonySearch` / `SimulatedAnnealing` / `ParticleSwarmOptimization`，输入都是 `model + x_train/y_train + x_valid/y_valid`，输出 `model / best_params / history / best_score`；`model` 必须实现 `SearchableModel`（见 `docs/CONTRACT.md` §3.4）。

`ml` 的模型节点（`Ridge` / `RandomForestRegressor` 等）只输出未训练规格，必须经过 `ml.TrainModel`（`model + x + y`）才能得到可预测模型；专家模型等本来就能预测的模型可以直接接预测节点。

**类型分水岭**：表数据流到 `dataset.SplitXY` 为止——它把一张表拆成 `x` / `y` 两个 array；再往后（`SplitTable` → `feature.StandardScale` → 训练 → `PredictModel` → `EvaluateRegression`）全是 array，最后评估把指标汇总回一张 table。编码（`feature.OneHotEncode`）、打乱（`dataset.ShuffleTable`）这类表操作放在 `SplitXY` 之前。

### 6.1 dataio「数据源」

| 组件 | 输入 → 输出 | 关键参数（默认值） |
|---|---|---|
| `LoadCSV` 读取 CSV | — → `table` | `path`（必填）、`encoding`（utf-8 / gbk）、`sep`（`,`）、`header`（true） |
| `LoadJSON` 读取 JSON | — → `table` | `path`（必填） |
| `LoadExcel` 读取 Excel | — → `table` | `path`（必填，.xlsx/.xlsm；旧版 .xls 会提示另存为 xlsx）、`sheet`（空=第一张）、`header`（true） |
| `SaveCSV` 保存 CSV | `data`（table）→ — | `path`（必填）、`encoding`（utf-8 / utf-8-sig / gbk；Excel 直接打开选 utf-8-sig 或 gbk）、`index`（false） |
| `SaveExcel` 保存 Excel | `data`（table）→ — | `path`（必填，需 .xlsx）、`sheet`（Sheet1；文件里已有同名工作表时只替换它，其他工作表保留）、`index`（false） |
| `ConnectOracle` 连接 Oracle | — → `db`（connection） | `host`、`service`、`user`、`password`（必填）、`port`（1521）、`timeout`（15 秒） |
| `ConnectMySQL` 连接 MySQL | — → `db` | `host`、`database`、`user`、`password`（必填）、`port`（3306）、`charset`（utf8mb4）、`timeout`（15 秒） |
| `ConnectSQLServer` 连接 SQL Server | — → `db` | `host`、`database`、`user`、`password`（必填）、`port`（1433）、`driver`（ODBC Driver 17 for SQL Server）、`encrypt`（no）、`trust_certificate`（false）、`timeout`（15 秒） |
| `QueryTable` 查询表 | `db`（connection）→ `table` | `sql`（必填；单条 `SELECT` / `WITH` 查询；构造期拦多语句与 `INTO OUTFILE` / `INTO DUMPFILE`，执行期按方言再拦建表 / 读服务器文件 / 推进序列） |

- 一个连接组件可接多个 `QueryTable` 复用，不必每次查询各带一套连接参数。
- `QueryTable` 的保护分两层：**构造期语句检查**对所有数据库一致——单条查询、`SELECT` / `WITH` 开头、`WITH` 的 CTE 之后必须是 `SELECT`、拒绝 `INTO OUTFILE` / `INTO DUMPFILE`（方括号标识符按 SQL Server 规则跳过）；**执行期再按真实方言检查**：
  - SQL Server：拒绝顶层 `INTO`（`SELECT ... INTO <表>` 会建表）、`NEXT VALUE FOR`、`OPENROWSET` / `OPENQUERY`、`BULK`；查询超时由连接组件的 `timeout` 控制（`Connection.timeout`，秒）。
  - MySQL：拒绝 `LOAD_FILE` 与 `/*! ... */` 可执行注释；`--` 只有后跟空白才是注释，`#` 是行注释；会话只读由 `SET SESSION TRANSACTION READ ONLY` 强制，每次查询结束都会 `rollback`。
  - Oracle：每次查询前 `SET TRANSACTION READ ONLY`、查完 `rollback`，只读只覆盖该次事务。
  - 三个方言每次查询结束都会结束事务（MySQL / SQL Server 的连接可跨轮复用，不会一直读第一轮快照）。
  - SQL Server 没有数据库级只读保护，语句层之外的写操作仍要靠只读账号；只跑可信 SQL。
- `password` 支持 `${变量}` 引用环境变量；读写组件的 `path` 也支持 `${变量}`，写盘类会自动建父目录。

**Oracle 旧版服务器：thin / thick 模式**

`ConnectOracle` 默认走 thin 模式，不需要 Oracle 客户端，支持 Oracle 服务器 12.1 及以上（更低版本会报 `DPY-3010`）。要连 12.1 之前的旧版，在**启动 IceEngine / Studio / Platform 的进程环境变量**里设置 `ORACLE_CLIENT_LIB=<Instant Client 目录>`（该目录必须含 `oci.dll`，即 Instant Client 解压后的目录；路径按实际安装写），插件会在首次连接前调用 `init_oracle_client` 切到 thick 模式。

- 该变量只影响 Oracle 连接；不设置时行为不变，仍走 thin。
- 同一进程内 thick 初始化只发生一次，初始化后不能再切回 thin。
- 目录不对或缺少 `oci.dll` 时报「启用 Oracle thick 模式失败（ORACLE_CLIENT_LIB=…）」。

### 6.2 table「数据处理」

输入 `data`（table），输出 `table`；`ConcatTables` 是两张表。

| 组件 | 关键参数（默认值） |
|---|---|
| `SelectColumns` 选择列 | `columns`（必填数组）、`strict`（true：缺列报错） |
| `DropColumns` 删除列 | `columns`（必填数组） |
| `RenameColumns` 重命名列 | `mapping`（必填，JSON 对象，如 `{"old": "new"}`） |
| `CastColumn` 转换列类型 | `column`、`to`（int / float / str / bool / datetime，必填）、`errors`（raise / coerce） |
| `FilterRows` 筛选行 | `column`、`op`（eq / ne / gt / ge / lt / le / in / contains / notnull / isnull，必填）、`value`（按 JSON 写） |
| `SortRows` 排序 | `by`（必填数组）、`ascending`（true） |
| `HeadRows` 取前 N 行 | `n`（5） |
| `ConcatTables` 纵向拼接 | `first`、`second`（两张表）→ `table`；`ignore_index`（true） |
| `FillMissing` 填充缺失值 | `columns`（空=全部）、`strategy`（mean / median / mode / constant，必填）、`value`（constant 时）；可选接 `reference` 参考表 |
| `DropMissing` 删除缺失行 | `columns`（空=全部）、`how`（any / all） |
| `ValueCounts` 值计数 | `column`（必填）、`normalize`（false：输出次数） |

### 6.3 dataset「数据集处理」

| 组件 | 输入 → 输出 | 关键参数（默认值） |
|---|---|---|
| `SplitXY` 拆分 X / Y | `data`（table）→ `x`、`y`（array） | `feature`（必填数组）、`target`（必填） |
| `SplitTable` 切分训练/测试 | `x`、`y`（array）→ `x_train`、`x_test`、`y_train`、`y_test` | `test_size`（0.2）、`seed`（0） |
| `ShuffleTable` 打乱行序 | `data`（table）→ `table` | `seed`（0） |

### 6.4 feature「特征」

| 组件 | 输入 → 输出 | 关键参数（默认值） |
|---|---|---|
| `OneHotEncode` 独热编码 | `data`（table）→ `table` | `columns`（必填数组）、`max_values`（20）、`keep_original`（false） |
| `StandardScale` 标准化 | `x`（array）→ `x`（array） | 无 |

### 6.5 ml「机器学习回归」

5 个训练组件都是 `x`、`y`（array）→ `model`（`std_1.0@model`）：

| 组件 | 关键参数（默认值） |
|---|---|
| `LinearRegression` 线性回归 | `fit_intercept`（true） |
| `Ridge` 岭回归 | `alpha`（1.0）、`fit_intercept`（true） |
| `Lasso` Lasso 回归 | `alpha`（1.0）、`max_iter`（1000） |
| `RandomForestRegressor` 随机森林回归 | `n_estimators`（100）、`max_depth`（空=不限）、`random_state`（空） |
| `GradientBoostingRegressor` 梯度提升回归 | `n_estimators`（100）、`learning_rate`（0.1）、`max_depth`（3） |

| 组件 | 输入 → 输出 | 关键参数（默认值） |
|---|---|---|
| `PredictModel` 通用预测 | `model`（model）+ `x`（array）→ `predictions`（array） | 无 |
| `SaveModel` 保存模型 | `model`（model）→ `model` | `path`（必填） |
| `LoadModel` 加载模型 | — → `model`（model） | `path`（必填） |

模型文件与插件版本、模型类绑定：插件版本或模型类不匹配时 `LoadModel` 直接报错；引擎版本不匹配只在 stderr 警告、照常加载（引擎版本只影响行为兼容，不影响 pickle 能否读）。反序列化会执行文件里的代码，只加载可信来源的文件。

### 6.6 eval「评估」

| 组件 | 输入 → 输出 | 关键参数（默认值） |
|---|---|---|
| `EvaluateRegression` 回归评估 | `y_true`、`y_pred`（array）→ `metrics`（table，两列 metric / value） | `metrics`（默认 `["mse", "rmse", "mae", "r2", "mape"]`） |
