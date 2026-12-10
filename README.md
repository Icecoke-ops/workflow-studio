# workflow-studio

一个面向专业开发人员的**数据分析工作流执行引擎（IceEngine，包名 `iceengine`）**，外加一个本地 Web 可视化编辑器。

引擎只做一件事：按 JSON 描述把插件组件连成一张有向无环图，按依赖顺序执行。核心引擎纯标准库、零第三方依赖；第三方依赖只活在插件里。编辑器是可选的，命令行就能跑完整流程。

## 设计约定

- **引擎薄，插件厚**：引擎不理解业务，只负责加载、校验、排序、执行。
- **JSON 是唯一事实来源**：一个工作流就是一个 JSON 文件，没有数据库、没有隐藏状态。工作流文件习惯用 `.flow` 后缀，内容仍是 JSON；引擎按内容解析，不看扩展名。
- **插件是目录**：`plugins/<插件名>/`，目录名 == `PLUGIN_NAME`，声明与实现分离。zip 只作传输用途，引擎不再加载 zip。
- **类型不写进工作流**：端口类型来自插件 schema，JSON 里只写连到哪个节点的哪个端口。
- **只管 DAG**：循环暂不支持，有环直接报错。
- **引擎能独立跑**：只把 `iceengine/` 拷走就能用，不依赖 studio、frontend，也不依赖任何具体插件。

## 目录

| 目录 | 内容 |
|---|---|
| `iceengine/` | 工作流引擎：加载、校验、排序、执行、CLI，零第三方依赖 |
| `plugins/dataio/` | 数据源：CSV / JSON / Excel 读写，Oracle / MySQL / SQL Server 连接与查询（9 个组件） |
| `plugins/table/` | 数据处理：选列改列、过滤排序、缺失值、值计数（11 个组件） |
| `plugins/dataset/` | 数据集处理：拆分特征 / 目标、切训练/测试集、打乱行序（3 个组件） |
| `plugins/feature/` | 特征处理：独热编码、标准化（2 个组件） |
| `plugins/ml/` | 机器学习回归：5 个回归模型、训练、通用预测、模型保存与加载（9 个组件；依赖 numpy、scikit-learn、joblib） |
| `plugins/eval/` | 评估：回归指标（1 个组件；依赖 pandas、scikit-learn） |
| `plugins/search/` | 参数搜索：遗传算法、蚁群、模拟退火、粒子群（4 个组件；依赖 numpy、pandas） |
| `studio/` | 本地 Web 后端（标准库 `ThreadingHTTPServer`）：落地页、项目服务、前端构建产物 |
| `wfplatform/` | 运行平台：收图、常驻初始化、每图一个 worker（独立后端，不 import Studio） |
| `hooks/` | 执行钩子：日志、调试服务。与 `plugins/` 同级，**不进引擎包**，可单独分发 |
| `frontend/` | Vite + Vue 3 可视化编辑器源码 |
| `tools/` | 构建前端；`check_agent_docs.py` 核对 skill 文档的接口覆盖与计数（`python tools/check_agent_docs.py`） |
| `tests/` | 测试套件；`tests/fixtures/` 放示例工作流等夹具 |
| `docs/` | 对外契约文档 |

给智能体直接用的 skill 包（入口、接口参考、示例脚本、flow 模板）：[`docs/skill/SKILL.md`](docs/skill/SKILL.md)。

## 单独安装引擎

IceEngine 可以离开本仓库单独分发：发行名和导入名都是 `iceengine`（品牌名 IceEngine），wheel **只包含** `iceengine/` 和内置 `std` 类型，不含 plugins / hooks / Studio / Platform。

```bash
python -m pip wheel . --no-deps -w dist     # 构建 wheel
pip install dist/iceengine-*.whl      # 安装
iceengine --help                               # 安装后的命令行入口
iceengine plugins                              # 只看到 std，说明还没装插件
```

`iceengine run|validate|plugins` 与 `python -m iceengine ...` 完全等价。第三方项目依赖引擎时，公共接口只从 `iceengine.public` import；官方插件与钩子仍按目录分发，用 `-p <插件根>` 指定。构建与发布细节见 [`docs/packaging.md`](docs/packaging.md)。

## 内置组件

插件按**职责**分包，依赖也跟着分开：装不装 scikit-learn 决定你能不能用 `ml`，跟读不读 CSV 无关。

| 插件 | 组件 |
|---|---|
| `dataio`（pandas、openpyxl、oracledb、PyMySQL、pyodbc、cryptography） | `LoadCSV` `LoadJSON` `LoadExcel` `SaveCSV` `SaveExcel` `ConnectOracle` `ConnectMySQL` `ConnectSQLServer` `QueryTable` |
| `table`（pandas） | `SelectColumns` `DropColumns` `RenameColumns` `CastColumn` `FilterRows` `SortRows` `HeadRows` `ConcatTables` `FillMissing` `DropMissing` `ValueCounts` |
| `dataset`（pandas、numpy） | `SplitXY` `SplitTable` `ShuffleTable` |
| `feature`（pandas、scikit-learn） | `OneHotEncode` `StandardScale` |
| `ml`（numpy、scikit-learn、joblib） | `LinearRegression` `Ridge` `Lasso` `RandomForestRegressor` `GradientBoostingRegressor` `TrainModel` `PredictModel` `SaveModel` `LoadModel` |
| `eval`（pandas、scikit-learn） | `EvaluateRegression` |
| `search`（numpy、pandas） | `GeneticSearch` `AntColonySearch` `SimulatedAnnealing` `ParticleSwarmOptimization` |
| `std`（无第三方依赖） | 内置标准类型 `table` / `array` / `number` / `string` / `boolean` / `model`，没有组件 |

7 个目录插件共 39 个组件，加上引擎内置的 `std` 共 8 个插件（`/api/health` 的 `plugins` 为 8、`components` 为 39）。

`SplitXY` 把一张表拆成特征矩阵 `x` 和目标矩阵 `y`（都是 `std_1.0@array`），行序一一对应；`SplitTable` 再按同一组行切成 `x_train` / `x_test` / `y_train` / `y_test` 四份。`PredictModel` 接任何 `std_1.0@model`，所以模型插件换了也不用改流程。

## 快速开始

需要 Python 3.12。一次把依赖装齐——引擎本身零第三方依赖，不装也能用命令行；这里装的是 Studio 调试与官方示例插件需要的：

```bash
pip install -r requirements.txt
```

`pip install` 只装 Python 包：`pyodbc` 还需要系统里装有 ODBC 驱动（Windows 上装 “ODBC Driver 17 for SQL Server”，与 SQL Server 组件的默认驱动一致）；`oracledb` 默认走 thin 模式，不需要 Oracle 客户端。

官方插件源码就是 `plugins/<插件名>/` 目录，无需打包。装第三方插件：把它的 zip 传输包解压成**同名目录**（目录名必须等于 `PLUGIN_NAME`）放进 `plugins/`；改目录里的代码、新增插件目录都不用重启，下一次校验 / 执行会起新进程重扫插件根。要看新的插件 schema、计数或 `skipped` 快照，才需要「重启项目」。

**1. 准备数据**

示例工作流 `tests/fixtures/regression_demo.flow` 从 `${workspace}/data.csv` 读数据，仓库不附带任何数据文件。在工作目录放一个两列 CSV 就行，`x` 是特征、`y` 是目标：

```csv
x,y
0.0,1.2
1.0,3.1
2.0,4.9
```

**2. 命令行跑一个工作流**

```bash
python -m iceengine plugins                          # 列出插件、类型、组件和端口
python -m iceengine validate tests/fixtures/regression_demo.flow
python -m iceengine run tests/fixtures/regression_demo.flow
```

跑通的示例会打印每个节点的耗时和输出摘要，最后给出 MSE / RMSE / MAE / R² / MAPE，并把评估指标写到工作目录的 `regression_out.csv`。

**插件从哪加载**

默认扫两处：工程里的 `plugins/`（跟当前工作目录无关，永远是这个目录），加上 `-p/--plugins-dir` 指定的目录，可以写多个：

```bash
python -m iceengine run --plugins-dir D:\workspace\space --plugins-dir C:\analy_env auto_analy.json
```

每个目录只扫一层**插件目录**（子目录），不递归。目录不存在只警告并跳过，不中断。想只用自定义目录，把工程里的 `plugins/` 删掉即可。不同目录出现同名插件会直接报错，不会静默覆盖；没有 `components.py` 的子目录不是插件，进 `skipped` 并给出原因；插件根下的 `*.zip` 等文件直接忽略，不加载也不报错。

**环境变量**

路径这类东西不必每次写全，用环境变量传：

```bash
python -m iceengine -e DATA_DIR=D:\data -e MODEL_DIR=D:\models run auto_analy.json
```

优先级从高到低：命令行 `-e` > 工作流 JSON 顶层 `env` > 引擎自动注入。

引擎自动提供四个变量：`workspace`（启动时的工作目录）、`engine_version`（引擎版本）、`workflow`（本次运行的 JSON 路径）、`run_id`（每次运行唯一）。

插件里用 `iceengine.public.expand_env` 就能引用它们：

```python
from iceengine.public import expand_env
self.path = expand_env(config["path"])    # "${workspace}/data/sales.csv"
```

工作流自己需要的配置也能写在 JSON 顶层 `env` 里，可视化编辑器顶栏有「环境变量」按钮可以图形化编辑。

**3. 起可视化编辑器**

```bash
npm --prefix frontend install      # 首次需要
python tools/build_web.py          # 构建前端并拷贝到 studio/web
python -m studio                   # 起落地页，默认 8765
```

打开 <http://127.0.0.1:8765>，在落地页选一个项目目录（或直接输入路径），项目会以一个独立子进程、随机端口打开工作台的新标签页：左侧资源管理器直接读写该目录，`.flow` 进画布，其它文本只读预览，`Ctrl+S` 保存回盘。

- 一个项目一个进程，可以同时开多个项目，各占一个浏览器标签页，互不干扰。
- 项目目录下的 `plugins/` 是项目插件根，与引擎旁 `plugins/` 的全局插件一起加载；同名插件直接报错标出，没有 `components.py` 的子目录跳过并提示，根下的 zip 等文件直接忽略。
- 插件代码改动不用重启：下一次校验 / 执行会起新进程、从磁盘重扫插件根，新组件直接可用；「重启项目」用于刷新插件 schema、`skipped` 与计数快照。例外是项目服务启动时就加载失败（同名冲突、schema 不合法）：validate / run 会直接回加载错误，先修好文件再重启。调试会话本身是长生命周期子进程，但每次 `debug/start` 都会新起一个并重扫插件目录——改完插件重开调试即可；只有项目 `plugins/` 根目录本身是项目服务启动后才建的，才需要先重启项目。「关闭项目」结束对应子进程，落地页不受影响。
- 落地页与项目服务都只绑 `127.0.0.1`，并拒绝非本机 `Host` 与跨源 POST：服务没有认证，能连上端口的人就能调 `/api/run`、读写项目文件，所以不提供局域网暴露。

改完前端代码后重新执行 `python tools/build_web.py` 即可，刷新页面生效。

调试面板直连 `hooks/http_debug` 钩子，它依赖 `websockets`（已列在 `requirements.txt` 里）。没装的话 Studio 照样能起，但一开调试钩子会拒绝启动，错误文案会带当前版本与安装命令。调试用的是第三个独立进程，cwd 与 `/api/run` 一致，都是项目根。

## 发布与运行平台

Studio 顶栏的「发布」把当前图与插件打包提交给独立的运行平台（`wfplatform`，与 Studio 零 import、零依赖，只通过 HTTP 对接）：

```bash
python -m wfplatform        # 启动平台，默认 http://127.0.0.1:8680
```

- 发布成功只表示平台已受理；图能否执行要看 `GET http://127.0.0.1:8680/api/graphs/<uuid>` 的 `status`（`ready` 才可执行）。
- 每张图一个独立工作区 `<PLATFORM_WORKSPACE_DIR>/<uuid>/`（默认 `wfplatform/workspace/<uuid>/`），图里用 `${workspace}` 读写；删图时数据一起删。
- 接口、`list` / `submit` / `info` / `run` / `delete` 子命令、zip 契约与结果上限见 [`docs/skill/references/platform.md`](docs/skill/references/platform.md)。

## 工作流长什么样

```json
{
  "name": "regression_demo",
  "nodes": [
    {
      "id": "n1",
      "plugin": "dataio",
      "component": "LoadCSV",
      "config": { "path": "${workspace}/data.csv" },
      "inputs": {}
    },
    {
      "id": "n2",
      "plugin": "dataset",
      "component": "SplitXY",
      "config": { "feature": ["x"], "target": "y" },
      "inputs": { "data": { "from": "n1", "port": "table" } }
    },
    {
      "id": "n3",
      "plugin": "ml",
      "component": "LinearRegression",
      "config": {},
      "inputs": {}
    },
    {
      "id": "n4",
      "plugin": "ml",
      "component": "TrainModel",
      "config": {},
      "inputs": {
        "model": { "from": "n3", "port": "model" },
        "x": { "from": "n2", "port": "x" },
        "y": { "from": "n2", "port": "y" }
      }
    }
  ]
}
```

模型节点只输出“未训练规格”；真正训练要接 `ml.TrainModel`（`model + x + y`）。专家模型等本来就能预测的模型可以直接接预测节点。

节点只有五个字段：`id`、`plugin`、`component`、`config`、`inputs`。连线是 `inputs.<输入端口> = {"from": 上游节点 id, "port": 上游输出端口}`。没有输入的节点就是起点，不存在专门的 start 节点。文件内容就是这张图，扩展名 `.flow` 只是编辑器用来判断「点开它该进画布」；命令行接受任意扩展名的 JSON。

## 写一个插件

```
plugins/myp/              # 目录名必须等于 PLUGIN_NAME
├── __init__.py           # 必须有：每个含 .py 的目录都要有 __init__.py
├── requirements.txt      # 第三方依赖，一行一个
├── components.py         # 只放声明：PLUGIN_NAME / PLUGIN_VERSION / PLUGIN_TITLE / COMPONENTS
└── impl/                 # 组件实现，一个组件一个文件
    ├── __init__.py
    └── my_component.py
```

组件继承 `iceengine.public.Component`，实现三个静态 schema 方法和 `invoke`：

```python
from iceengine.public import Component

class MyComponent(Component):
    name = "MyComponent"
    title = "我的组件"
    desc = "一句话说明"

    @staticmethod
    def config_schema():  return {"n": {"type": "integer", "title": "数量", "default": 10}}
    @staticmethod
    def input_schema():   return {"data": {"types": ["std_1.0@table"], "title": "输入"}}
    @staticmethod
    def output_schema():  return {"result": {"type": "std_1.0@table", "title": "输出"}}

    def __init__(self, config):
        self.n = config["n"]

    def invoke(self):
        return {"result": ...}   # 必须覆盖 output_schema 的全部端口
```

类型标识是 `插件名_版本@类型名`，例如 `std_1.0@table`。插件内可以直接写短名（`table`）表示自己的类型，写全名表示引用别的插件的类型。引擎内置 `std` 命名空间提供 `table` / `array` / `number` / `string` / `boolean` / `model` 六个标准类型。

写好即用：目录放进 `plugins/` 就会被加载，目录名必须与 `PLUGIN_NAME` 一致。要分发就打成 zip 传输，对方解压成同名目录放进自己的 `plugins/`。

完整的字段规则（schema 里每个键的含义、类型规则、工作流字段白名单）看 **[docs/CONTRACT.md](docs/CONTRACT.md)**。

## 写一个钩子

钩子挂在引擎执行的每个阶段上，用来打日志、做单步调试、接外部监控。引擎只提供事件表和分发器，**具体钩子都放 `hooks/` 下**，既不属于引擎也不属于插件，可以单独分发。

一个钩子是一个目录（或单个 `.py`），必须提供 `install(ctx)`：

```python
# hooks/my_log/hook.py
def install(ctx):
    ctx.on("node_end", on_node_end)

def on_node_end(data, execution):
    print(f"{data['node']} 用了 {data['duration_ms']:.1f} ms")
```

```bash
python -m iceengine run --hook hooks/my_log tests/fixtures/regression_demo.flow
```

回调签名是 `fn(data, execution)`，**原地改 `data` 就生效**（引擎只回读该事件允许改的字段，其余忽略）。比如 `node_invoke_before` 能改节点输入、`node_end` 能改输出、`workflow_loaded` 能改整张图。目录里有 `__init__.py` 时按 Python 包加载，可以拆成多个文件。

八个事件、每个事件的数据形状与可改字段、以及调试钩子的 WebSocket 协议，见 **[docs/CONTRACT.md](docs/CONTRACT.md) 第 9 节**。

三个官方钩子：

| 钩子 | 用途 |
|---|---|
| `hooks/result_file/` | 只注册 `run_end`，把最终结果写成 JSON，`-e hook_result_path=...` |
| `hooks/http_debug/` | WebSocket 调试服务，Studio 的调试面板直连它，`-e hook_port=... -e hook_port_file=... -e hook_token=...`（`hook_port` 省略或 `0` 由系统分配，实际端口写进 `hook_port_file`） |
| `hooks/run_log/` | 每次运行写一条记录（JSON），平台默认启用；`-e run_log_dir=...` / `-e run_log_label=...` / `-e run_log_source=...` |

钩子参数一律走 `-e KEY=VALUE`，不占命令行参数。一节只允许一个 `--hook`（多个钩子没法保证输入输出结构一致）。

## 测试

```bash
python tests/run_all.py            # 全量用例（引擎、插件、CLI、Studio、前端、平台）
python tests/run_all.py --only iceengine   # 只跑引擎/插件/钩子
python tests/run_all.py --only studio      # Studio + 前端 + 契约
python tests/run_all.py --only platform    # 运行平台
python tests/smoke.py              # 端到端冒烟
python tests/test_studio_api.py    # Web 后端接口
```

测试只证明「已覆盖的路径没坏」。维护者在发版前另有两道只读审查（逻辑审查、减法审查），属于内部流程，不随仓库发布。

每个测试文件都能单独运行，例如 `python tests/test_loader.py`。

## 开发约定

对外行为以 **[docs/CONTRACT.md](docs/CONTRACT.md)** 为准——插件格式、类型规则、工作流 JSON、HTTP API。改动契约要同时改文档和 `studio/contract.py` 里的校验器。

仓库只包含产品代码与对外文档；内部协作文档（文件归属、团队规则、本机环境）不进版本库。

## 许可证

MIT，见 [LICENSE](LICENSE)。
