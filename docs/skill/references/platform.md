# 运行平台（wfplatform）

> 平台是**独立后端**：只依赖 `engine/`，不 import `studio/` 与 `frontend/`，两者之间只有 HTTP。
> Studio 里只有一个「发布」动作把图交过来；图提交后由平台常驻托管，每张图跑在自己的子进程里。

## 0. 和 Studio 的分工

| | Studio（开发期） | 运行平台（wfplatform） |
|---|---|---|
| 角色 | 编辑、校验、调试、试跑 | 收图、常驻初始化、按 UUID 执行 |
| 输入 | 项目目录里的 `.flow` + 插件目录 | zip：根下 `flow.json` + `plugins/` |
| 进程 | launcher + 项目服务 | 平台服务 + 每张图一个 worker 子进程 |
| 对接 | 发布时调平台一次 `POST /api/graphs` | 不 import Studio，也不依赖 frontend |

- 平台的图代码在**独立子进程**里跑：崩了不会带走平台服务，CPU / 内存也按图隔离。
- 平台没有「编辑/更新图」的接口；改图 = 删除旧图后重新发布。
- 智能体侧：Studio 的项目文件仍然走 `scripts/`；平台没有配套脚本，用本文件里的 HTTP 或 CLI。

## 1. 启动与 CLI

```bash
python -m wfplatform            # 启动 HTTP 服务；Ctrl+C 停止并关掉所有子进程
python -m wfplatform list
python -m wfplatform submit graph.zip --wait
python -m wfplatform info <uuid>
python -m wfplatform run <uuid>
python -m wfplatform delete <uuid>
```

- 默认监听 `http://127.0.0.1:8680`（`PLATFORM_PORT` 可改）。
- 三个环境变量：`PLATFORM_PORT`、`PLATFORM_DATA_DIR`（图定义根，默认 `wfplatform/data`）、`PLATFORM_WORKSPACE_DIR`（工作区根，默认 `wfplatform/workspace`）。
- 其余配置集中在 `wfplatform/config.py`（见 §7）。
- CLI 是**短命进程**：每条命令自己恢复清单，命令结束就停掉自己起的子进程。因此：
  - `submit --wait` 会等到初始化结束，打印 `uuid  status  name`；
  - `run` 打印结构化结果（没有 HTTP 响应最外层的 `uuid`）；
  - `list` / `info` 看到的是新进程的清单，已存在的图显示 `pending`，不是常驻服务里的实时 `ready`/`error`；
  - 不要和常驻服务同时对同一张图 `run`（两个进程会各起一个执行子进程）。

## 2. 状态与生命周期

状态机：`pending → initializing → ready | error`。

| status | 含义 | `run` 的行为 |
|---|---|---|
| `pending` | 已落盘，还没初始化 | 自动触发初始化，等它完成再跑 |
| `initializing` | 后台正在加载插件、建节点实例 | 等初始化完成再跑 |
| `ready` | 可执行 | 复用常驻 worker 执行 |
| `error` | 初始化失败，或 worker 崩溃 / 执行超时 / 结果序列化失败 | 回 `409`，先 `POST /init` 重试 |

- **提交后可以直接 `run`**，不必先轮询：`run` 内部会等初始化。
- `init` 一次建好全部节点实例并常驻；后续 `run` 复用实例（模型、连接等不用每次重载）。
- 同一张图的 `run` 串行（平台内一把锁排队）；不同图各自一个 worker，可并行。
- 平台进程重启后，所有图恢复为 `pending`（持久化的 `meta.json` 只存 `pending`），首次 `run` / `init` 再初始化；`error`、`last_result` 只保留在当前平台进程内，重启后清空。
- **执行期失败不会把图置 `error`**：节点报错回 `200 + ok:false`，图仍 `ready`，`last_result.ok=false`。只有初始化失败、worker 崩溃、执行超时、结果序列化失败（如输出对象的 `__repr__` 抛异常，本次 `run` 回 `409`）才是 `error`。

## 3. HTTP API

- base：`http://127.0.0.1:8680`（默认；换端口时同步改）。
- 只允许来源 IP 在白名单里的请求（默认仅 `127.0.0.1`、`::1`，支持 CIDR），否则 `403`；**只校验 IP，不校验端口**，也没有 token。
- 错误统一 `{"ok": false, "error": "<文案>"}` + 状态码；**成功响应形状各不相同**，注意有的没有 `ok` 包装（列表就是裸数组）。
- 请求 / 响应都是 UTF-8 JSON；只有 `POST /api/graphs` 的 body 是 zip 原始字节。

### GET /api/graphs

```bash
curl -sS http://127.0.0.1:8680/api/graphs
```

`200`，**裸数组**（没有 `ok` 包装）：

```json
[
  {
    "uuid": "1dc67c93-f56f-46d4-80be-561c2a018deb",
    "name": "发布项目插件",
    "created_at": "2026-12-01T10:28:14+08:00",
    "status": "ready",
    "error": null,
    "last_result": {"ok": true, "run_id": "20261208-133007-d898", "duration_ms": 406.6},
    "run": {
      "state": "ended",
      "started_at": "2026-12-08T13:30:07.525+08:00",
      "elapsed_ms": 407,
      "pid": 26928,
      "cpu_ms": 531,
      "peak_rss_mb": 65.2,
      "timeout_s": null
    }
  }
]
```

- 每条七键：`uuid` / `name` / `created_at` / `status` / `error` / `last_result` / `run`，与 `GET /api/graphs/{uuid}` **同源同形状**——一轮请求就够，不必为看 `error` / `last_result` / `run` 逐张拉详情。顺序不保证。
- `error`：**仅** `status=error` 时是错误原文（与详情接口同一份文案），其余状态一律 `null`。
- `last_result`：当前平台进程里最近一次 `run` 的摘要 `{ok, run_id, duration_ms}`；没跑过或平台重启后为 `null`。
- `run`：就是详情接口那个 `run`，同一个 `manager.run_info()` 的七键整对象（`state` / `started_at` / `elapsed_ms` / `pid` / `cpu_ms` / `peak_rss_mb` / `timeout_s`）。`state ∈ idle|running|ended|failed|timeout`；资源取不到是 `null`，不填 `0`；`timeout_s` 只在 `state=timeout` 时是整数秒。运行中的图 `elapsed_ms` 是现算的，列表不会为它多等——逐个取只是内存读。

### POST /api/graphs

body 是 zip 的**原始字节**（不是 JSON / multipart）；必须带 `Content-Length`（缺了回 `411`），`Content-Type` 不校验。

```bash
curl -sS -X POST http://127.0.0.1:8680/api/graphs \
  -H "Content-Type: application/zip" \
  --data-binary @graph.zip
```

`201`：

```json
{"uuid": "4ef520f8-84d7-4d72-9b18-a850fc44bf82", "status": "initializing"}
```

- `name` 取自 zip 里 `flow.json` 的 `name`（HTTP 没有单独的 name 字段）。
- 平台收到后立即分配 UUID 并开始初始化；`status` 固定是 `initializing`。
- 包结构、大小、成员名规则见 §5；图数量上限 `16`（`MAX_GRAPHS`）。

错误：

| 状态码 | 形状 | 场景 |
|---|---|---|
| `400` | `{"ok":false,"error":"请求体为空"}` | `Content-Length: 0` |
| `400` | `{"ok":false,"error":"不是有效的 zip 包"}` | body 不是 zip |
| `400` | `{"ok":false,"error":"包内只允许 flow.json 与 plugins/（发现其它顶层内容）"}` | 包结构不合法（文案随原因变化） |
| `400` | `{"ok":false,"error":"图数量已达上限（16）"}` | 已存在 16 张图 |
| `411` | `{"ok":false,"error":"缺少 Content-Length"}` | 没声明长度 |
| `413` | `{"ok":false,"error":"图包超过大小上限（20971520 字节）"}` | zip > 20 MiB |

### GET /api/graphs/{uuid}

```bash
curl -sS http://127.0.0.1:8680/api/graphs/4ef520f8-84d7-4d72-9b18-a850fc44bf82
```

`200`：

```json
{
  "uuid": "4ef520f8-84d7-4d72-9b18-a850fc44bf82",
  "name": "平台最小示例：读 CSV 选列写回",
  "created_at": "2026-12-01T10:26:35+08:00",
  "status": "ready",
  "error": null,
  "last_result": {"ok": true, "run_id": "20261201-102635-7b34", "duration_ms": 619.9}
}
```

- `error`：`status=error` 时的原因，否则 `null`。
- `last_result`：当前平台进程里最近一次 `run` 的摘要 `{ok, run_id, duration_ms}`；没跑过或平台重启后为 `null`。
- UUID 不存在或格式不合法：`404` + `{"ok":false,"error":"图不存在"}`。

### POST /api/graphs/{uuid}/run

同步执行一次，阻塞到跑完（上限 `RUN_TIMEOUT=300` 秒）。提交后不必等 `ready`，直接调即可。

```bash
curl -sS -X POST http://127.0.0.1:8680/api/graphs/4ef520f8-84d7-4d72-9b18-a850fc44bf82/run
```

`200`（成功；节点输出是**结构化值**，不是 Studio `/api/run` 的预览字符串）：

```json
{
  "uuid": "4ef520f8-84d7-4d72-9b18-a850fc44bf82",
  "ok": true,
  "flow": {
    "name": "平台最小示例：读 CSV 选列写回",
    "run_id": "20261201-102635-7b34",
    "engine": "0.8.1",
    "started_at": "2026-12-01T10:26:35.819+08:00",
    "finished_at": "2026-12-01T10:26:36.440+08:00",
    "duration_ms": 619.9
  },
  "errors": [],
  "order": ["load", "select", "save"],
  "nodes": [
    {
      "id": "load",
      "component": "dataio.LoadCSV",
      "ms": 615.86,
      "outputs": {
        "table": {
          "type": "DataFrame",
          "rows": 2,
          "columns": ["a", "b"],
          "data": [[1, 2], [3, 4]],
          "truncated": false
        }
      },
      "error": null
    },
    {
      "id": "select",
      "component": "table.SelectColumns",
      "ms": 0.7,
      "outputs": {
        "table": {
          "type": "DataFrame",
          "rows": 2,
          "columns": ["a"],
          "data": [[1], [3]],
          "truncated": false
        }
      },
      "error": null
    },
    {
      "id": "save",
      "component": "dataio.SaveCSV",
      "ms": 3.25,
      "outputs": {},
      "error": null
    }
  ]
}
```

- `flow.engine` 是引擎版本，示例数字随发版变化。
- `nodes[].ms` 是节点耗时（毫秒，两位小数）；`nodes[].outputs` 按输出端口名给结构化值。
- 输出值形状：
  - DataFrame：`{"type":"DataFrame","rows","columns","data":[[...]],"truncated":bool}`；
  - Series：`{"type":"Series","name","length","data":[...],"truncated":bool}`；
  - ndarray：`{"type":"ndarray","shape","dtype","data":...,"truncated":bool}`；
  - 其它对象：`{"type":"repr","value":"<repr 前 500 字符>"}`；
  - 标量 / 字符串 / list / dict 原样。
- 执行期失败仍是 `200`：`ok:false`，原因进 `errors` 与失败节点的 `error`，后续节点不出现；图保持 `ready`。例如：

```json
{
  "uuid": "4ef520f8-84d7-4d72-9b18-a850fc44bf82",
  "ok": false,
  "flow": {"name": "平台最小示例：读 CSV 选列写回", "run_id": "20261201-102637-f7c0", "engine": "0.8.1", "started_at": "2026-12-01T10:26:37.058+08:00", "finished_at": "2026-12-01T10:26:37.680+08:00", "duration_ms": 622.5},
  "errors": ["节点 load（dataio.LoadCSV）执行失败：[Errno 2] No such file or directory: '/data.csv'"],
  "order": ["load", "select", "save"],
  "nodes": [
    {"id": "load", "component": "dataio.LoadCSV", "ms": 0.0, "outputs": {}, "error": "节点 load（dataio.LoadCSV）执行失败：[Errno 2] No such file or directory: '/data.csv'"}
  ]
}
```

错误文案里不会出现宿主机绝对路径：工作区 / 图目录前缀会被去掉，其余盘符或 UNC 路径显示为 `<路径>`（示例里的 `/data.csv` 就是去掉工作区前缀后的剩余部分）。

错误码：

| 状态码 | 形状 | 场景 |
|---|---|---|
| `404` | `{"ok":false,"error":"图不存在"}` | UUID 不存在 / 不合法 |
| `409` | `{"ok":false,"error":"<原因>"}` | 图处于 `error`、初始化失败、worker 崩溃、执行超时（`执行超时（300 秒）`）、初始化超时 |

### 结果大小上限

平台对一次 `run` 分两层限制：

1. **表格按行缩**：序列化从 `RESULT_MAX_ROWS=100` 行起；整份载荷超过 `RESULT_MAX_BYTES=1,000,000` 字节时，把表格类值（DataFrame / Series / ndarray）的 `max_rows` 折半重试。**只影响表格类**；`list` / `str` / 嵌套 `dict` 等非表格值不截断，可能本身就超过上限。
2. **wire 硬截断**：整份响应仍超 `1,000,000` 字节时：
   - 从最后一个节点开始清空 `nodes[].outputs`，给该节点加 `"truncated": true`，顶层加 `"truncated": true`；
   - 仍超：清空 `order` 与 `nodes`，`errors` 只保留前 5 条；
   - 再超：回最小信封 `{"uuid": ..., "ok": ..., "errors": ["结果过大，已截断"], "order": [], "nodes": [], "truncated": true}`。

它**不会把单个字符串或字段切短**，而是整块丢弃；表格值自己的 `truncated` 只表示 `data` 是原表的前 N 行。要看完整结果，让节点用 `SaveCSV` 等落盘类组件写到 `${workspace}`。

### POST /api/graphs/{uuid}/init

重新初始化：停掉旧 worker、清空 `error`、用同一份图定义再初始化；**UUID 不变**。初始化失败后用它重试。

```bash
curl -sS -X POST http://127.0.0.1:8680/api/graphs/4ef520f8-84d7-4d72-9b18-a850fc44bf82/init
```

`200`，返回 meta（形状与详情同源，但 `error` / `last_result` 只在有值时出现）：

```json
{
  "uuid": "4ef520f8-84d7-4d72-9b18-a850fc44bf82",
  "name": "平台最小示例：读 CSV 选列写回",
  "created_at": "2026-12-01T10:26:35+08:00",
  "status": "ready",
  "last_result": {"ok": true, "run_id": "20261201-102635-7b34", "duration_ms": 619.9}
}
```

- 阻塞到初始化结束；初始化失败本身是 `200 + status:"error"`（文案在 `error`），不是 `409`。
- `409` 只用于：图正在 `pending` / `initializing`（`图正在初始化`），或初始化等待超时。
- `404`：UUID 不存在。

### DELETE /api/graphs/{uuid}

```bash
curl -sS -X DELETE http://127.0.0.1:8680/api/graphs/4ef520f8-84d7-4d72-9b18-a850fc44bf82
```

- `200` + `{"ok": true}`：停 worker、删图定义目录、删工作区（数据一起删）。
- `404`：UUID 不存在。
- `500`：删除落盘失败（`{"ok":false,"error":"..."}`）。

### 其它

- 不支持的方法回 `405` + `{"ok":false,"error":"不支持的请求方法"}`。
- `GET /` 是平台自带的只读首页，不是 API。

## 4. 工作区

- 每张图一个工作区：`<PLATFORM_WORKSPACE_DIR>/<uuid>/`（默认 `wfplatform/workspace/<uuid>/`）。
- 平台把工作区注入为引擎环境变量 `workspace`；flow 里写 `${workspace}/data.csv` 就读写这个目录。`init` 传入的 `workspace` 优先级高于 flow 自己的 `env`。
- 工作区在提交时创建，`run` / `init` 之间保留，`DELETE` 时连同数据一起删。
- 平台**没有文件读写接口**：输入数据由宿主 / 部署侧放进工作区，或由图自己生成；结果要么留在 `run` 响应里，要么由节点写到 `${workspace}` 后另行读取。
- 图定义目录：`<PLATFORM_DATA_DIR>/graphs/<uuid>/{flow.json, plugins/, meta.json}`；不要手工改运行中的图。

## 5. zip 契约

平台收到的 zip 必须满足：

```
flow.json
plugins/<PLUGIN_NAME>/...
```

- `flow.json` 必需，UTF-8（可带 BOM），内容必须是 JSON 对象；`name` 用作图名。
- `plugins/` 装图用到的插件，结构就是标准插件目录（`__init__.py`、`components.py`、实现模块）。
- **插件必须自包含**：平台只加载包内 `plugins/`，不读仓库全局插件目录，也不装 `requirements.txt`；依赖必须在平台运行环境里已安装。
- 平台只用 `flow.json` + `plugins/`；根下出现其它内容直接拒绝。
- 成员名拒绝：绝对路径 / 盘符、`..`、控制字符、以点或空格结尾、Windows 保留名；重复成员按大小写不敏感判重。
- 上限：zip ≤ 20 MiB（`20971520` 字节）、成员数 ≤ 500、解压后 ≤ 100 MiB。
- 平台按 `utf-8-sig` 读 `flow.json`；加密 zip、不支持的压缩方法会回 `400`。

## 6. 从 Studio 发布

发布接口在**项目服务**上（不是 launcher）：

```bash
curl -sS -X POST http://127.0.0.1:<项目服务端口>/api/publish \
  -H "Content-Type: application/json" \
  --data-binary '{"flow":"flows/demo.flow"}'
```

`200` 成功：

```json
{"ok": true, "errors": [], "uuid": "1dc67c93-f56f-46d4-80be-561c2a018deb", "status": "initializing"}
```

`200` 失败（业务失败，不是 4xx）：

```json
{"ok": false, "errors": ["图文件不存在：flows/nope.flow"]}
```

- `flow` 是**项目内相对路径**，越界由 Studio 拒绝；缺字段 / 非字符串回 `400 {"ok":false,"errors":["请求体缺少 flow 字符串"]}`。
- 平台地址来自 `STUDIO_PLATFORM_URL`（默认 `http://127.0.0.1:8680`，末尾 `/` 自动去掉）。连不上、超时都回 `ok:false`；超时文案会写明「结果未知，重试前先确认」——不要盲目重发。
- 发布 = 读 flow 原文件字节 + 按磁盘重扫**全局与项目的目录插件**（跳过符号链接 / junction / `__pycache__` / `.pyc`），打包后 POST 平台 `/api/graphs`。新装的项目插件下一次发布就会进包，不依赖 Studio 启动时的注册表快照。
- **发布成功 ≠ 图能跑**：平台初始化时才校验 flow、加载插件。必须查 `GET /api/graphs/<uuid>` 的 `status` / `error`；`status=error` 时按 `error` 修插件或 flow，再 `POST /init` 或重新发布。
- 同名插件冲突、包超过 20 MiB 等发布前置错误回 `ok:false` + `errors`。
- 不经过 Studio 也可以手工打 zip 直接 `POST /api/graphs`（§3、§5）。

## 7. 配置与访问控制

全部集中在 `wfplatform/config.py`：

| 配置 | 默认值 | 说明 |
|---|---|---|
| `HOST` | `127.0.0.1` | 固定，只监听本机 |
| `PORT` | `8680` | 环境变量 `PLATFORM_PORT` 可改 |
| `ALLOWED_IPS` | `["127.0.0.1", "::1"]` | 来源 IP 白名单，支持 CIDR；**不校验端口**，不在名单回 `403` |
| `DATA_DIR` | `wfplatform/data` | 环境变量 `PLATFORM_DATA_DIR` 可改 |
| `WORKSPACE_DIR` | `wfplatform/workspace` | 环境变量 `PLATFORM_WORKSPACE_DIR` 可改 |
| `MAX_GRAPHS` | `16` | 图数量上限 |
| `INIT_TIMEOUT` | `60` 秒 | 子进程启动 / 初始化超时 |
| `RUN_TIMEOUT` | `300` 秒 | 单次执行超时 |
| `WORKER_STOP_TIMEOUT` | `5` 秒 | 正常停止子进程的宽限 |
| `RESULT_MAX_ROWS` | `100` | 序列化初始行数 |
| `RESULT_MAX_BYTES` | `1_000_000` | 单次响应上限（先缩行，再 wire 截断） |
| `MAX_ZIP_BYTES` | `20971520`（20 MiB） | zip 大小上限 |
| `MAX_ZIP_MEMBERS` | `500` | zip 成员数上限 |
| `MAX_UNPACKED_BYTES` | `104857600`（100 MiB） | 解压后大小上限 |

- 服务没有认证 / token：**能连上端口的人都能提交、执行、删除图**。只绑本机、只做来源 IP 白名单，不要暴露到网络。
- `ALLOWED_IPS` 只看来源 IP，不看端口；`403` 文案是 `{"ok":false,"error":"来源 IP 不在白名单"}`。

## 8. 边界（接口做不到的）

- 没有图更新 / 替换接口：`DELETE` 旧图后重新提交；`init` 只重初始化同一份定义。
- 没有文件读写、目录浏览接口：工作区数据靠宿主 / 部署侧放入，或图自己写。
- 没有取消执行、进度推送、日志流：`run` 同步阻塞到结束或超时。
- 没有认证、多租户、配额、分页、搜索。
- 一张图一个 worker 进程；`MAX_GRAPHS=16`。
- 结果只按 §3 的规则截断，不保证非表格值一定小于 1 MB。
