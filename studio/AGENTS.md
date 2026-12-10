# studio/：本地开发环境

- 只改 `studio/` 与 `frontend/`；前端构建产物落在 `studio/web/`，构建命令 `python tools/build_web.py`。
- 不 import `wfplatform` / `plugins` / `hooks`；引擎能力只从 `iceengine.public` 取。
- 不要在 Studio 主进程里跑图：校验、执行、调试一律起独立子进程（`python -m iceengine ...`）。
- 与 Platform 的唯一联系是发布按钮调用它的 HTTP 接口，不要互相 import。
- 门禁：`python tests/run_all.py --only studio`。
