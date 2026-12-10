# hooks/：执行钩子

- 每个钩子自包含；不进 `iceengine/` 包；不跨钩子 import；不 import `studio` / `wfplatform` / `plugins`。
- 只从 `iceengine.public` 取引擎能力。
- 钩子依赖写在本目录的 `requirements.txt`，根 `requirements.txt` 可按需 `-r` 引入。
- 门禁：`python tests/run_all.py --only iceengine`（钩子测试归在 iceengine 组）。
