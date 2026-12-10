# iceengine/：IceEngine 工作流引擎

引擎必须能脱离 studio / wfplatform / frontend / 所有官方插件单独运行。

- 只改 `iceengine/`；需要别的模块配合时先说明接口，不要顺手改别的目录。
- 模块级只 import 标准库和 `iceengine.*`；pandas / numpy 只能在函数内惰性 import（没装也要能加载引擎）。
- 引擎内部模块互相用相对 import；对外公共面只维护 `iceengine/public.py`。
- 插件 / 宿主 / 第三方只允许从 `iceengine.public` 取能力；`loader` / `registry` / `runner` 等是内部实现。
- 新增公共导出时同步更新 `iceengine/public.py` 的 `__all__` 和 `tests/test_boundaries.py`。
- 门禁：`python tests/run_all.py --only iceengine`。
- 版本号只在 `iceengine/__init__.py` 维护，`pyproject.toml` 动态读取；功能提交不要改版本号。
