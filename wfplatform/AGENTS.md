# wfplatform/：部署运行平台

- 只改 `wfplatform/`；这是独立后端，不 import `studio`。
- 引擎能力只从 `iceengine.public` 取；图执行只放在 worker 子进程，不在平台主进程里跑。
- 与 Studio 的唯一联系是接收发布请求，不要互相 import、也不要共用一个进程。
- `wfplatform/data/`、`wfplatform/workspace/` 是运行时目录，不进仓库。
- 门禁：`python tests/run_all.py --only platform`。
