# 插件：目录结构、最小可跑骨架、安装路径

> **读这份文件的时机**：要写/改插件、要装第三方插件、或 `/api/project` 的 `skipped` 里有条目不知道为什么时。只用现成插件组工作流的话，读 `flows.md` 就够，不用看这份。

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

组件类契约（`engine/api.py`，少实现抽象方法在加载期就报错）：

- 继承 `engine.api.Component`；`name` 是合法标识符且本插件内唯一，`title` / `desc` 必须是字符串。
- 实现三个 static 方法 `config_schema()` / `input_schema()` / `output_schema()`，以及 `__init__(self, config)`、`invoke(self, **inputs)`；`close()` 可选。
- `config` 进 `__init__` 前已按 schema 校验并补齐默认值。
- `invoke` 必须返回 `dict`，键集合必须与 `output_schema()` **完全相等**；多一个少一个都报「返回端口不匹配」。
- 只依赖 `engine.api` 的公共接口（`Component`、`PredictorModel`、`expand_env`）；`engine.loader` / `engine.registry` 这类内部模块没有契约保证。
- 可选 `types.py`：`TYPES = {"短类型名": "说明"}`，声明本插件的自定义类型。

最小可跑骨架（真跑验证过；用 `file.py write` 在项目里写入 `plugins/demo/` 这两个文件，下一次 `flow.py validate` / `run` 就能用 `demo.Echo`；要看 `plugin.py list` 的 schema，restart 后可见）：

```python
# plugins/demo/components.py
from engine.api import Component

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

修好或删掉项目插件目录（经 `scripts/file.py`）后，下一次 `validate` / `run` 即重新加载；`project.py info` 的 `skipped` 要 restart 才更新。全局侧的坏目录由用户/宿主处理。CLI（`python -m engine plugins`）是严格模式，坏插件会直接报错退出，适合离线排查。
