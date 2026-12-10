# 引擎独立分发

Engine 可以在不携带 Studio / Platform / 官方插件的情况下单独打包分发。发行信息：

| 项 | 值 |
|---|---|
| 发行名（PyPI / pip） | `workflow-engine` |
| 导入名 | `engine` |
| 命令行入口 | `engine`（等价于 `python -m engine`） |
| 运行时依赖 | 无（零第三方依赖） |
| Python | >= 3.12 |

## 构建与安装

```bash
python -m pip wheel . --no-deps -w dist
pip install dist/workflow_engine-*.whl
engine --help
```

用虚拟环境 `pip install .` 也可以；开发时可用 `pip install -e .`。

## wheel 里有什么

- `engine/` 全部源码，包括内置 `std` 类型；
- 控制台脚本 `engine`；
- 许可证与元数据。

**不包含** `studio/`、`wfplatform/`、`plugins/`、`hooks/`、`frontend/`。这是 `pyproject.toml` 里
`[tool.setuptools] packages = ["engine"]` 决定的，`tests/test_boundaries.py` 会检查它没有被改宽。

## 插件怎么来

安装后的引擎默认只加载内置 `std`，不会去扫 site-packages 旁边的目录。插件仍按目录分发：

```bash
engine plugins -p ./plugins                 # 扫描指定插件根
engine run -p ./plugins flow.json
```

源码检出时，`python -m engine` 会自动带上仓库的 `plugins/`；安装成 wheel 后没有这个目录，
CLI 不再打印“插件目录不存在”的警告。第三方项目也可以在自己的代码里
`Registry().load("<插件根>")` 来嵌入执行。

## 公共接口

外部代码（插件、钩子、宿主、第三方项目）**只允许**从 `engine.public` import：

- 插件 SDK：`Component`、`PredictorModel`、`expand_env`、`check_array`；
- 宿主：`Registry`、`prepare`、`run_once`、`execute`、`run`、`serialize`；
- 校验：`load_workflow`、`validate`、`Workflow`；
- 异常：`WorkflowError` 及其子类。

`engine.loader`、`engine.registry`、`engine.runner` 等都是内部实现，没有兼容承诺。
`tests/test_boundaries.py` 会扫描各模块的 import，阻止外部代码引用内部模块。

## 版本号

单一来源是 `engine/__init__.py` 的 `__version__`；`pyproject.toml` 用
`dynamic = ["version"]` 读取它，不要在别处再抄一份。功能提交不改版本号，发版时统一改。

## 发布前检查

```bash
python tests/run_all.py
python tests/run_all.py --only engine
python -m pip wheel . --no-deps -w dist
```

再装一次 wheel 做冒烟：`engine --help`、`engine plugins`、以及一个最小 flow 的 `validate` / `run`。

## 对外发布前的一个决策

发行名是 `workflow-engine`，但导入名是 `engine`。`engine` 是一个很通用的顶层包名，
公开发布前如果担心与用户环境里同名包冲突，可以一次性把导入名改成 `workflow_engine`
（目录、CLI 的 `python -m` 模块名、各模块 import 一起改，边界测试会兜住遗漏）。
当前保持 `engine`，避免把“拆边界”和“全量重命名”混在同一批改动里。
