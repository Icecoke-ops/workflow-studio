---
name: workflow-studio
description: 当用户要求创建、编辑、校验、执行 workflow-studio 的工作流（.flow 文件），读写其项目文件、查看可用插件与组件，或把图发布到运行平台（wfplatform）、按 UUID 执行/查看托管图时使用；也用于排查工作流校验/执行失败。
---

# workflow-studio

本地数据分析工作流的开发环境：一个项目目录 + 若干 JSON `.flow` 文件，引擎按 DAG 顺序执行插件组件，`studio` 提供 launcher（项目管理）与项目服务（文件、校验、执行）。开发与试跑用本包 `scripts/` 里的脚本，**不需要自己写 HTTP 请求**；要把图交给独立的**运行平台**长期托管，见下面的「运行平台」一节。

## 快速开始

脚本都在本包 `scripts/`，纯标准库，Windows 下 `python` 直接跑：

```bash
python scripts/project.py list
```

- **项目用 ID 寻址**：`project.py list` 里每个项目有 6 位字母 ID（如 `AbCdEf`）；其余命令一律 `--project AbCdEf`。ID **大小写敏感**，抄错一个字母会得到「没有 id 为 … 的项目」。
- 项目由宿主/前端打开与关闭，skill 里**没有** `open` / `close`；脚本只在**已打开**的项目里工作。
- `--launcher`：默认取环境变量 `WFS_LAUNCHER`，再默认 `http://127.0.0.1:8765`。
- `--project`：默认取环境变量 `WFS_PROJECT`（存的是**项目 ID**，不是路径）。
- 与项目服务打交道的命令，开始前会先做一次 **5 秒健康检查**：服务没响应就立刻报错退出，不会挂住；`project.py list` / `restart` 只与 launcher 通信，不做这个预检（`restart` 正是卡死时的恢复动作）。
- 除 `flow.py get`（直接输出 flow 原文）和 `-h/--help`（普通帮助文本）外，stdout 只有 JSON（成功也带 `"ok": true`）。
- 失败看 `errors`（数组）与 `status`（HTTP 状态码；连接失败为 `null`）。
- 退出码：`0` 成功；`1` 业务失败（`ok:false`、HTTP/连接错误、未知 ID）；`2` 参数或用法错误。

安装（由用户/宿主完成）：把整个目录复制到智能体 skill 目录并命名为 `workflow-studio/`（目录名须与 frontmatter 的 `name` 一致）。

## 功能表

| 要做的事 | 命令 |
|---|---|
| 列出已打开的项目（拿 ID） | `python scripts/project.py list` |
| 项目概况（引擎、插件数、skipped） | `python scripts/project.py info --project ID` |
| 重启项目（刷新插件 schema / 计数快照时用） | `python scripts/project.py restart --project ID` |
| 列目录（只一层） | `python scripts/file.py ls --project ID [--path P]` |
| 读文件 | `python scripts/file.py read --project ID --path P` |
| 新建 / 整文件覆盖写 | `python scripts/file.py write --project ID --path P --text T`（或 `--from F`、`-` 读 stdin） |
| 新建目录 | `python scripts/file.py mkdir --project ID --path P` |
| 改名 / 删除 / 查版本 | `python scripts/file.py rename --project ID --path P --name N`；`delete`；`stat --project ID --path P` |
| 插件与组件清单（不含 schema） | `python scripts/plugin.py list --project ID` |
| 单个组件的三个 schema | `python scripts/plugin.py schema --project ID table.SelectColumns` |
| 读 flow 原文 | `python scripts/flow.py get --project ID --path P` |
| 写 flow（先验 JSON 再写） | `python scripts/flow.py put --project ID --path P --from F`（或 `-` 读 stdin） |
| 校验 flow | `python scripts/flow.py validate --project ID TARGET` |
| 执行 flow | `python scripts/flow.py run --project ID TARGET`（默认不限超时，可用 `--timeout SECONDS` 限） |

`TARGET` 只接受**项目内相对路径**（如 `flows/demo.flow`）；本地文件不能当 TARGET，要先把内容经 `file.py write` 或 `flow.py put --from` 写进项目。改已有 flow：`flow.py get` 拿原文 → 改 JSON → `flow.py put` 整文件写回（没有节点级 patch）。

## 一条完整序列（可直接照抄）

以下命令都在 skill 目录下执行；`AbCdEf` 是示例 ID，换成 `project.py list` 里的真实值；`./data.csv` 是本地输入文件（没有就先用 `file.py write --text` 造一个小 CSV）。

```bash
# 1. 找到项目 ID（项目由宿主/前端打开，脚本不负责打开）
python scripts/project.py list

# 2. 输入数据经接口写进项目（不要本地拷贝）
python scripts/file.py write --project AbCdEf --path data.csv --from ./data.csv

# 3. 建 flows 目录，把本包自带的三节点模板写进项目
python scripts/file.py mkdir --project AbCdEf --path flows
python scripts/flow.py put --project AbCdEf --path flows/demo.flow --from flows/three_nodes.flow

# 4. 校验（错误一次列全）
python scripts/flow.py validate --project AbCdEf flows/demo.flow

# 5. 执行，看每个节点的 outputs 预览
python scripts/flow.py run --project AbCdEf flows/demo.flow

# 6. 读结果文件（模板末尾的 SaveCSV 写出的）
python scripts/file.py read --project AbCdEf --path result.csv

# 7. 结束：项目保持打开，由宿主/前端关闭，不要自己关
```

写完 flow 先 `validate` 再 `run`；报错按 `references/errors.md` 的文案对照改。

## 多轮实验怎么组织（建议，不是规则）

Studio 没有内置版本管理，flow 和结果就是普通文件，怎么放由你按任务判断：

- **默认原地改**：小改动、跑完就能验证、不需要事后对比 → `get` 出来改完 `put` 回原路径，结果文件原地覆盖。
- **要留对比就另起文件名**：比较几轮优化的结果、可能回退、或要让用户事后复看 → `get` 后 `put` 到新路径（如 `flows/demo.2.flow`），结果也另起名（如 `result.2.csv`），别覆盖上一轮。

## 组件不够用时（建议，不是规则）

引擎自带的组件（`dataio` / `table` / `dataset` / `feature` / `ml` / `eval`，标准类型在 `std`）覆盖常用、标准的能力，不是全能。如果发现必须靠多个节点来回拼、给节点塞不合适的参数、或者跑完再补一步清洗，才勉强凑出想要的结果——那缺的通常是**组件**，不是流程；建议新写一个组件，而不是拿现有组件拼个「差不多」的。

反过来也别为一次性需求造插件：简单的、一次性的目标，现有节点能干净组合出来就照旧组合。写新组件落在项目内相对路径 `plugins/<PLUGIN_NAME>/`，按铁律用 `file.py` 写，下一次 `flow.py validate` / `run` 就会加载（不用 restart）；目录契约、四常量、组件类契约和最小骨架都在 `references/plugins.md`。具体要不要造，由你按「这个能力会不会被重复用到」来判断。

## 插件

插件是插件根下的子目录 `plugins/<PLUGIN_NAME>/`：必须有 `__init__.py` 与 `components.py`；`components.py` 导出 `PLUGIN_NAME`（**必须等于目录名**）、`PLUGIN_VERSION`（形如 `1.0`）、`PLUGIN_TITLE`、非空 `COMPONENTS` 列表；组件继承 `iceengine.public.Component`，实现三个 schema 方法与 `invoke`。

- **项目插件**（项目内相对路径 `plugins/<PLUGIN_NAME>/`）是项目内文件：装、改、删、改名一律用 `file.py mkdir` / `write` / `rename` / `delete` 把文件写进项目，**不要**用本地文件工具、也不要自己写脚本直接操作磁盘——插件代码也不例外。写完/改完，下一次校验或执行会重扫插件根；要让 `plugin.py list` / `project.py info` 的快照更新再 restart。
- **全局插件**（引擎自带的 `plugins/`）是引擎侧安装目录，脚本没有对应接口：只能由**用户/宿主**安装，**不要**试图用接口或本地工具去改它。
- 改完插件**不用** restart：每次 `flow.py validate` / `run` 都起新进程、从磁盘重扫插件根，下一次调用就用新代码（新建 `plugins/<PLUGIN_NAME>/` 也一样）。`plugin.py list`、`project.py info`、前端配置表单看的是项目服务启动时的快照，要更新才 restart。
- 例外：项目服务**启动时**就加载失败（同名冲突、schema 不合法）时，`validate` / `run` 会直接回加载错误，必须先修好文件再 `project.py restart`。
- 坏插件 / 缺 `components.py` 只进 `project.py info` 的 `skipped`（带原因），不报错；修好或删掉后，下一次校验/执行即重新加载，`info` 的 `skipped` 要 restart 才更新。
- 目录契约、最小可跑骨架、安装路径见 `references/plugins.md`；自带插件与组件的名字、端口、关键参数速查见该文件第 6 节。

## 运行平台（发布后的图跑在哪里）

Studio 是开发期工具。需要长期托管、按 UUID 反复执行时，图交给独立的**运行平台**（`wfplatform`）：它和 Studio 零 import、零依赖，只通过 HTTP 对接。Studio 顶栏的「发布」把当前图与插件打成 zip 交给平台；平台给每张图一个 UUID 和独立工作区，图在自己的子进程里跑。

```bash
python -m wfplatform          # 启动平台，默认 http://127.0.0.1:8680
python -m wfplatform list     # 运维子命令：list / submit / info / run / delete
```

- 发布成功只代表平台受理；图能不能跑，看 `GET /api/graphs/<uuid>` 的 `status` / `error`（`ready` 才是可用）。
- 工作区 `<工作区根>/<uuid>/` 就是图里的 `${workspace}`；删图时数据一起删。
- 平台只加载 zip 包内的 `plugins/`，不读 Studio 仓库的全局插件目录；插件必须自包含。
- 接口逐条说明、zip 契约、工作区、结果截断与错误码见 `references/platform.md`。

## 什么时候读哪份

| 需要什么 | 读 |
|---|---|
| 写插件、插件目录、安装路径、skipped 定位、自带组件速查 | `references/plugins.md` |
| flow 字段、config/inputs、改节点、校验错误怎么改 | `references/flows.md` |
| 错误文案对照与排查顺序 | `references/errors.md` |
| 脚本没覆盖的路由、状态码、CLI、调试 WS 的底层协议 | `references/api.md` |
| 发布到运行平台、平台的 HTTP / CLI、zip 契约、工作区与结果截断 | `references/platform.md` |
| 可直接当模板的 flow | `flows/*.flow` |

## 铁律

1. **只走脚本，不直接读写项目文件**：项目内文件（**包括 `plugins/` 里的插件代码**）一律用 `file.py` 写入，不要用本地文件工具改项目目录；读本地文件只用于 `--from` / stdin 上传，不能当 TARGET。
2. **不要自己拼 HTTP 请求或猜端口**：launcher 与项目服务地址都由脚本处理。
3. **插件代码改动会重扫**：下一次 `flow.py validate` / `run` 就用新代码，不用 restart；只有看新 schema / `skipped` / 计数快照才 restart。
4. **项目用 ID 寻址，不要自己 open/close**：项目由宿主/前端管理；`list` 里没有的 ID 就问用户/宿主，不要猜、也不要自己起项目。
