# IceEngine 独立分发

IceEngine 可以在不携带 Studio / Platform / 官方插件的情况下单独打包分发。发行信息：

| 项 | 值 |
|---|---|
| 品牌名 | IceEngine |
| 发行名（PyPI / pip） | `iceengine` |
| 导入名 | `iceengine` |
| 命令行入口 | `iceengine`（等价于 `python -m iceengine`） |
| 运行时依赖 | 无（零第三方依赖） |
| Python | >= 3.12 |

## 构建与安装

```bash
python -m pip wheel . --no-deps -w dist
pip install dist/iceengine-*.whl
iceengine --help
```

用虚拟环境 `pip install .` 也可以；开发时可用 `pip install -e .`。

## wheel 里有什么

- `iceengine/` 全部源码，包括内置 `std` 类型；
- 控制台脚本 `iceengine`；
- 许可证与元数据。

**不包含** `studio/`、`wfplatform/`、`plugins/`、`hooks/`、`frontend/`。这是 `pyproject.toml` 里
`[tool.setuptools] packages = ["iceengine"]` 决定的，`tests/test_boundaries.py` 会检查它没有被改宽。

## 插件怎么来

安装后的引擎默认只加载内置 `std`，不会去扫 site-packages 旁边的目录。插件仍按目录分发：

```bash
iceengine plugins -p ./plugins                 # 扫描指定插件根
iceengine run -p ./plugins flow.json
```

源码检出时，`python -m iceengine` 会自动带上仓库的 `plugins/`；安装成 wheel 后没有这个目录，
CLI 不再打印“插件目录不存在”的警告。第三方项目也可以在自己的代码里
`Registry().load("<插件根>")` 来嵌入执行。

## 公共接口

外部代码（插件、钩子、宿主、第三方项目）**只允许**从 `iceengine.public` import：

- 插件 SDK：`Component`、`PredictorModel`、`TrainableModel`、`SearchableModel`、`expand_env`、`check_array`、`check_search_space`；
- 宿主：`Registry`、`prepare`、`run_once`、`execute`、`run`、`serialize`；
- 校验：`load_workflow`、`validate`、`Workflow`；
- 异常：`WorkflowError` 及其子类。

`iceengine.loader`、`iceengine.registry`、`iceengine.runner` 等都是内部实现，没有兼容承诺。
`tests/test_boundaries.py` 会扫描各模块的 import，阻止外部代码引用内部模块。

## 版本号

单一来源是 `iceengine/__init__.py` 的 `__version__`；`pyproject.toml` 用
`dynamic = ["version"]` 读取它，不要在别处再抄一份。功能提交不改版本号，发版时统一改。

## 发布前检查

```bash
python tests/run_all.py
python tests/run_all.py --only iceengine
python -m pip wheel . --no-deps -w dist
```

再装一次 wheel 做冒烟：`iceengine --help`、`iceengine plugins`、以及一个最小 flow 的 `validate` / `run`。

## 品牌与标识符

品牌名统一写 **IceEngine**；代码里的目录、Import、命令行标识符统一用全小写 `iceengine`，
避免 Windows/macOS 大小写不敏感文件系统上的麻烦。发行名与导入名现在是一致的，
不再存在通用顶层名 `engine` 的冲突风险。
