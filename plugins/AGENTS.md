# plugins/：官方参考插件

- 每个插件是自包含目录：不跨插件 import，不共享公共辅助函数，宁可两处重复几行。
- 只从 `iceengine.public` 取引擎能力；`iceengine.loader` / `iceengine.registry` 等内部模块一律不碰。
- 插件名 == 目录名 == `PLUGIN_NAME`；声明（`components.py`）与实现（`impl/`）分离。
- 依赖写在本目录的 `requirements.txt`，保持不锁版本（引擎只检查是否安装）；锁定版本由根 `requirements.txt` 负责。
- 门禁：`python tests/run_all.py --only iceengine`（插件测试归在 iceengine 组）。
