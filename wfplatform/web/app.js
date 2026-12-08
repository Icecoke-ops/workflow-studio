'use strict'

// 轮询：有图在初始化、或本页面正在执行时快轮询；全部静止后放慢，避免空转。
// 页面隐藏时完全不发请求，切回前台立刻刷一次。
const POLL_FAST_MS = 2000
const POLL_IDLE_MS = 10000

// 详情里的原始 JSON 超过这个长度就只显示前面一段（结果本身可能接近 1 MB）
const RAW_JSON_LIMIT = 200000

// 运行记录一次拉多少条（与接口的 limit 约定一致）
const RUNS_PAGE = 50

// 端口预览折叠阈值：超长或行数多就先折叠，点「展开全文」看全
const PREVIEW_CLAMP_CHARS = 320
const PREVIEW_CLAMP_LINES = 6

// ---- 纯函数（Node 里可直接取值跑单测，不依赖 DOM） ----------------------

/**
 * 图状态 -> 徽章文案与色档。
 * 色档只有三种语义：ok（绿）/ fail（红）/ neutral（灰），进行中用 busy。
 * 未知状态原样显示，绝不假装它是正常态。
 */
function statusInfo(status) {
  switch (status) {
    case 'pending':
      return { label: '待初始化', tone: 'neutral' }
    case 'initializing':
      return { label: '初始化中', tone: 'busy' }
    case 'ready':
      return { label: '就绪', tone: 'ok' }
    case 'error':
      return { label: '错误', tone: 'fail' }
    default:
      return { label: status ? String(status) : '未知', tone: 'neutral' }
  }
}

/** 一次运行的状态 -> 徽章；未知状态用中性灰并原样显示。 */
function runStatusInfo(status) {
  const text = typeof status === 'string' ? status.trim() : ''
  if (text === 'ok') return { label: '成功', tone: 'ok' }
  if (text === 'failed') return { label: '失败', tone: 'fail' }
  return { label: text || '未知', tone: 'neutral' }
}

// ---- 进程层运行态（详情响应里的 run 字段） ------------------------------
// 契约：GET /api/graphs/<uuid> 增加 run{state,started_at,elapsed_ms,pid,cpu_ms,peak_rss_mb}。
// 后端没上线时详情里没有 run —— 一律按 idle 处理，界面上不许多出任何空壳。
const RUN_STATES = ['idle', 'running', 'ended', 'failed', 'timeout']

/** 只认有限的非负数：取不到一律 null，绝不补 0、不造估算值。 */
function numberOrNull(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null
}

/**
 * 超时上限（秒）：只认正整数；null / 0 / 负数 / 小数 / 字符串一律 null。
 * 它是机器可读字段，前端只读它，绝不去解析 error 文案里的「1 秒」。
 */
function timeoutSecondsOrNull(value) {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : null
}

/**
 * run 字段归一（纯函数）：缺失 / null / 字符串 / 数组 一律降级。
 * - 整块不是对象、或 state 不是字符串 -> idle（不显示任何运行态）
 * - state 是不认识的字符串 -> 原样留着，中性灰徽标照写，不假装成功
 * - elapsed_ms / pid / cpu_ms / peak_rss_mb 非数字或负数 -> null（不造 0）
 * - timeout_s 只收正整数，其余（含后端给的 null）一律 null，绝不拼出「undefined 秒」
 */
function normalizeRunState(raw) {
  const source = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  const text = typeof source.state === 'string' ? source.state.trim() : ''
  const state = text || 'idle'
  return {
    state,
    known: RUN_STATES.includes(state),
    started_at:
      typeof source.started_at === 'string' && source.started_at ? source.started_at : null,
    elapsed_ms: numberOrNull(source.elapsed_ms),
    pid: numberOrNull(source.pid),
    cpu_ms: numberOrNull(source.cpu_ms),
    peak_rss_mb: numberOrNull(source.peak_rss_mb),
    timeout_s: timeoutSecondsOrNull(source.timeout_s),
  }
}

/**
 * 运行态 -> 徽标文案与色档（纯函数）。
 * timeout 单独走琥珀色：和 failed 的红分开，让「卡住了」和「算错了」一眼分得开。
 * 认不出的 state 用中性灰并把原值照写出来。
 */
function runStateInfo(run) {
  const state = run && typeof run.state === 'string' ? run.state : 'idle'
  switch (state) {
    case 'ended':
      return { label: '成功', tone: 'ok' }
    case 'failed':
      return { label: '失败', tone: 'fail' }
    case 'timeout':
      return { label: '执行超时', tone: 'timeout' }
    case 'running':
      return { label: '正在跑', tone: 'busy' }
    case 'idle':
      return { label: '', tone: 'neutral' }
    default:
      return { label: state, tone: 'neutral' }
  }
}

/**
 * 超时 notice 的最终文案（纯函数）：后端定案 timeout 才说超时，秒数只取 run.timeout_s。
 * 字段缺失 / 坏值就退化成不带括号那句，绝不出现「undefined 秒」「NaN 秒」。
 */
function timeoutNoticeText(run) {
  const seconds = run ? timeoutSecondsOrNull(run.timeout_s) : null
  return seconds === null ? '执行超时，已中止' : `执行超时，已中止（上限 ${seconds} 秒）`
}

/** 峰值内存段：取不到就不显示（空串），不补 0。 */
function formatMemory(mb) {
  if (typeof mb !== 'number' || !Number.isFinite(mb) || mb < 0) return ''
  return `${mb < 10 ? mb.toFixed(1) : String(Math.round(mb))} MB`
}

/**
 * 显示用的已用时长（纯函数）。
 * 每次轮询用新的 elapsed_ms 校准，两次轮询之间用本地时钟平滑递增；
 * 校准值取「后端样本」与「上次样本 + 本地增量」的较大者，所以显示值不会倒退。
 * 返回毫秒数；样本与本地锚点都不可用时返回 null（不显示时长段）。
 */
function smoothElapsed(sample, anchor, now, last) {
  const base = numberOrNull(sample)
  const at = anchor ? numberOrNull(anchor.at) : null
  const anchorBase = anchor ? numberOrNull(anchor.elapsed) : null
  const delta = at === null ? 0 : Math.max(0, now - at)
  let value = null
  if (base !== null) {
    value = anchorBase === null ? base : Math.max(base, anchorBase + delta)
  } else if (anchorBase !== null) {
    value = anchorBase + delta
  }
  const previous = numberOrNull(last)
  if (previous !== null) value = value === null ? previous : Math.max(value, previous)
  return value
}

/** ISO 时间戳 -> 本地 `YYYY-MM-DD HH:mm:ss`；空值给破折号，解析不了就原样返回。 */
function formatTime(value) {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  const pad = (number) => String(number).padStart(2, '0')
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  )
}

/** 毫秒 -> `740 ms` / `7.4 s`；没有数据时给破折号。 */
function formatDuration(ms) {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '—'
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`
}

/** 错误/输出摘要：多行压成一行，超长截断加省略号。 */
function summarize(text, max = 160) {
  if (text === null || text === undefined) return ''
  const flat = String(text).replace(/\s+/g, ' ').trim()
  return flat.length > max ? `${flat.slice(0, max - 1)}…` : flat
}

/**
 * 运行记录「确实为空」（接口 200 + 空数组）时的空态文案：超时 / 进程级失败是钩子来不及写，属必然。
 * idle / ended / 无 run 不多话，保持原空态。
 */
function runsEmptyText(state) {
  if (state === 'timeout') return '最近一次执行超时，未产出运行记录（见上方执行状态）'
  if (state === 'failed') return '本次执行未产出运行记录'
  return '这张图还没有运行记录。执行一次后这里会出现记录。'
}

/**
 * 404 的一句人话：后端只说「图不存在」时不重复拼一遍；带了别的原因（例如以后的细节）才接在后面。
 * notice 与面板的「本次执行」都走这一个函数，别两处各写一遍。
 */
function notFoundText(message) {
  const text = typeof message === 'string' ? message.trim() : ''
  if (!text || text === '图不存在') return '图不存在或已被删除'
  return `图不存在或已被删除：${text}`
}

/** 按执行顺序排列节点；不在 order 里的节点保持原有相对顺序排在最后。 */
function orderNodes(nodes, order) {
  const list = Array.isArray(nodes) ? nodes.slice() : []
  if (!Array.isArray(order) || order.length === 0) return list
  const rank = new Map(order.map((id, index) => [id, index]))
  const last = Number.MAX_SAFE_INTEGER
  return list
    .map((node, index) => ({ node, index, rank: rank.has(node.id) ? rank.get(node.id) : last }))
    .sort((left, right) => left.rank - right.rank || left.index - right.index)
    .map((item) => item.node)
}

/** 单端口输出 -> 一行摘要；引擎按类型给了 type/形状，照它写，别把整份数据塞进列表。 */
function outputSummary(value, max = 90) {
  if (value === null || value === undefined) return 'null'
  if (typeof value === 'string') return summarize(value, max)
  if (typeof value !== 'object') return String(value)
  if (Array.isArray(value)) return `${value.length} 项`
  if (value.type === 'DataFrame') {
    const columns = Array.isArray(value.columns) ? value.columns.length : 0
    const cut = value.truncated ? '（已截断）' : ''
    return `DataFrame ${value.rows} 行 × ${columns} 列${cut}`
  }
  if (value.type === 'Series') {
    return `Series ${value.length} 项${value.truncated ? '（已截断）' : ''}`
  }
  if (value.type === 'ndarray') {
    const shape = Array.isArray(value.shape) ? value.shape.join('×') : '?'
    return `ndarray (${shape})${value.truncated ? '（已截断）' : ''}`
  }
  if (value.type === 'repr') return summarize(value.value, max)
  return summarize(JSON.stringify(value), max)
}

/** 运行记录列表里的一行：缺字段/类型不对一律降级成空值，绝不让整页报错。 */
function normalizeRunSummary(raw) {
  const item = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  const runId = typeof item.run_id === 'string' ? item.run_id.trim() : ''
  const startedText = typeof item.started_at === 'string' ? item.started_at : ''
  const startedBad = Boolean(startedText) && Number.isNaN(Date.parse(startedText))
  const duration =
    typeof item.duration_ms === 'number' && Number.isFinite(item.duration_ms)
      ? item.duration_ms
      : null
  return {
    runId,
    startedText,
    startedBad,
    status: typeof item.status === 'string' ? item.status : '',
    duration,
    label: typeof item.label === 'string' ? item.label : '',
    // 没有 run_id、或 started_at 解析不了 -> 不可读：行照样显示，点它不发请求
    readable: Boolean(runId) && !startedBad,
    reason: !runId ? '缺少 run_id' : startedBad ? 'started_at 解析失败' : '',
  }
}

/** 一条完整运行记录（契约 §10）：认不出的版本、缺字段、错类型都按空处理。 */
function normalizeRunRecord(raw) {
  const rec = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  const asObject = (value) =>
    value && typeof value === 'object' && !Array.isArray(value) ? value : {}
  const version = typeof rec.v === 'number' && Number.isFinite(rec.v) ? rec.v : 1
  const duration =
    typeof rec.duration_ms === 'number' && Number.isFinite(rec.duration_ms)
      ? rec.duration_ms
      : null
  return {
    version,
    newer: version > 1,
    runId: typeof rec.run_id === 'string' ? rec.run_id : '',
    status: typeof rec.status === 'string' ? rec.status : '',
    startedText: typeof rec.started_at === 'string' ? rec.started_at : '',
    duration,
    label: typeof rec.label === 'string' ? rec.label : '',
    source: typeof rec.source === 'string' ? rec.source : '',
    env: asObject(asObject(rec.input).env),
    output: asObject(rec.output),
    errors: asObject(rec.errors),
    error: typeof rec.error === 'string' ? rec.error : '',
    truncated: rec.truncated === true,
  }
}

/** 端口预览值 -> 可显示文本；非字符串就序列化，序列化不了给破折号。 */
function previewText(value) {
  if (typeof value === 'string') return value
  if (value === null || value === undefined) return '—'
  if (typeof value !== 'object') return String(value)
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return '—'
  }
}

/** 这段预览要不要折叠。 */
function needsClamp(text) {
  if (typeof text !== 'string') return false
  return text.length > PREVIEW_CLAMP_CHARS || text.split('\n').length > PREVIEW_CLAMP_LINES
}

/** 盒子里的短标签：按字符数截断，避免 SVG 里溢出。 */
function clipText(text, max) {
  const value = String(text === null || text === undefined ? '' : text)
  return value.length > max ? `${value.slice(0, max - 1)}…` : value
}

// 预览布局尺寸（纯前端计算，flow.json 里没有坐标，也不读编辑器的 addition 块）
const FLOW_LAYOUT = { nodeW: 176, nodeH: 46, gapX: 56, gapY: 18, pad: 16 }

/**
 * flow 定义 -> 可画的只读图：按 inputs 反推边，入度 0 的当第一层，BFS/Kahn 分层。
 * 同一层按出现顺序排开；有环或孤岛兜底成最后一列，绝不进死循环。
 * 任何坏数据（缺 id、连线指向不存在的节点、自环）都跳过并计数。
 */
function flowToGraph(flow) {
  const source = flow && typeof flow === 'object' && !Array.isArray(flow) ? flow : {}
  const rawNodes = Array.isArray(source.nodes) ? source.nodes : []
  const nodes = []
  const seen = new Set()
  for (const raw of rawNodes) {
    if (!raw || typeof raw !== 'object') continue
    const rawId = raw.id
    const id =
      typeof rawId === 'string'
        ? rawId
        : typeof rawId === 'number' && Number.isFinite(rawId)
          ? String(rawId)
          : ''
    if (!id || seen.has(id)) continue
    seen.add(id)
    const plugin = typeof raw.plugin === 'string' ? raw.plugin.trim() : ''
    const component = typeof raw.component === 'string' ? raw.component.trim() : ''
    nodes.push({
      id,
      // 节点标题用组件 id（plugin.component），不自己编中文名
      subtitle: [plugin, component].filter(Boolean).join('.'),
      inputs:
        raw.inputs && typeof raw.inputs === 'object' && !Array.isArray(raw.inputs)
          ? raw.inputs
          : {},
    })
  }
  if (!nodes.length) return { nodes: [], edges: [], width: 0, height: 0, skipped: 0, terminals: 0 }

  const known = new Set(nodes.map((node) => node.id))
  const edges = []
  let skipped = 0
  for (const node of nodes) {
    for (const [port, link] of Object.entries(node.inputs)) {
      const rawFrom = link && typeof link === 'object' ? link.from : null
      const fromId =
        typeof rawFrom === 'string'
          ? rawFrom
          : typeof rawFrom === 'number' && Number.isFinite(rawFrom)
            ? String(rawFrom)
            : ''
      if (!fromId || !known.has(fromId) || fromId === node.id) {
        skipped += 1 // 自环或来源不存在：不画，也不参与分层
        continue
      }
      const fromPort = link && typeof link.port === 'string' ? link.port : ''
      edges.push({ from: fromId, to: node.id, fromPort, toPort: port })
    }
  }

  const outEdges = new Map(nodes.map((node) => [node.id, []]))
  const indegree = new Map(nodes.map((node) => [node.id, 0]))
  for (const edge of edges) {
    outEdges.get(edge.from).push(edge.to)
    indegree.set(edge.to, indegree.get(edge.to) + 1)
  }

  // Kahn：源节点在第 0 层，其余取「父层 + 1」的最大值（最长路径分层）
  const layer = new Map()
  const queue = []
  for (const node of nodes) {
    if (indegree.get(node.id) === 0) {
      layer.set(node.id, 0)
      queue.push(node.id)
    }
  }
  let head = 0
  while (head < queue.length) {
    const id = queue[head]
    head += 1
    const current = layer.get(id) || 0
    for (const next of outEdges.get(id)) {
      const depth = Math.max(layer.has(next) ? layer.get(next) : 0, current + 1)
      layer.set(next, depth)
      indegree.set(next, indegree.get(next) - 1)
      if (indegree.get(next) === 0) queue.push(next)
    }
  }
  let maxLayer = 0
  for (const depth of layer.values()) maxLayer = Math.max(maxLayer, depth)
  // 环里排不到的节点：全部塞进最后多出来的一列，不死循环
  const leftover = nodes.filter((node) => !layer.has(node.id))
  if (leftover.length) {
    maxLayer += 1
    for (const node of leftover) layer.set(node.id, maxLayer)
  }

  const columns = []
  for (let index = 0; index <= maxLayer; index += 1) columns.push([])
  for (const node of nodes) columns[layer.get(node.id)].push(node) // nodes 已按出现顺序

  const rows = Math.max(1, ...columns.map((column) => column.length))
  const width =
    FLOW_LAYOUT.pad * 2 + columns.length * FLOW_LAYOUT.nodeW + (columns.length - 1) * FLOW_LAYOUT.gapX
  const height = FLOW_LAYOUT.pad * 2 + rows * FLOW_LAYOUT.nodeH + (rows - 1) * FLOW_LAYOUT.gapY

  const positions = new Map()
  columns.forEach((column, columnIndex) => {
    const columnHeight =
      column.length * FLOW_LAYOUT.nodeH + Math.max(0, column.length - 1) * FLOW_LAYOUT.gapY
    const top = (height - FLOW_LAYOUT.pad * 2 - columnHeight) / 2 + FLOW_LAYOUT.pad
    column.forEach((node, rowIndex) => {
      positions.set(node.id, {
        x: FLOW_LAYOUT.pad + columnIndex * (FLOW_LAYOUT.nodeW + FLOW_LAYOUT.gapX),
        y: top + rowIndex * (FLOW_LAYOUT.nodeH + FLOW_LAYOUT.gapY),
      })
    })
  })

  const placedNodes = nodes.map((node) => ({
    ...node,
    ...positions.get(node.id),
    terminal: outEdges.get(node.id).length === 0,
  }))
  const placedEdges = edges.map((edge) => ({
    ...edge,
    from: positions.get(edge.from),
    to: positions.get(edge.to),
  }))

  return {
    nodes: placedNodes,
    edges: placedEdges,
    width,
    height,
    skipped,
    terminals: placedNodes.filter((node) => node.terminal).length,
  }
}

// ---- MOCK：运行记录 / 图定义接口未上线时的本地假数据 ---------------------
// MOCK: 图定义与运行记录；接口上线后删掉或保持默认关闭（?mock-runs=1 / ?mock-flow=1 或 localStorage 同名键）

// ?mock-run=timeout 的合成 run 里 timeout_s 就是这个值（秒）。
// 要复现「字段缺失」的退化文案：URL 加 ?mock-nos=1，或直接把这里改成 null。
const MOCK_TIMEOUT_S = 300
const MOCK_LONG_PREVIEW = (() => {
  const lines = ['DataFrame shape=(200, 5)', 'columns=[date, x, y, pred, resid]']
  for (let index = 0; index < 60; index += 1) {
    lines.push(
      `${String(index).padStart(3, '0')}  2026-12-0${(index % 9) + 1}  ` +
        `x=${(index * 1.37).toFixed(3)}  y=${(index * 0.62 + 1.5).toFixed(3)}  ` +
        `pred=${(index * 0.61 + 1.52).toFixed(3)}  resid=${(0.01 * (index % 7)).toFixed(4)}`,
    )
  }
  lines.push('…（还有 138 行，预览已折叠）')
  return lines.join('\n')
})()

const MOCK_FLOW = {
  name: 'mock-regression_demo',
  nodes: [
    {
      id: 'n1',
      plugin: 'dataio',
      component: 'LoadCSV',
      config: { path: '${workspace}/data.csv' },
      inputs: {},
    },
    {
      id: 'n2',
      plugin: 'dataset',
      component: 'SplitXY',
      config: { feature: ['x'], target: 'y' },
      inputs: { data: { from: 'n1', port: 'table' } },
    },
    {
      id: 'n3',
      plugin: 'dataset',
      component: 'SplitTable',
      config: { seed: 42 },
      inputs: { x: { from: 'n2', port: 'x' }, y: { from: 'n2', port: 'y' } },
    },
    {
      id: 'n4',
      plugin: 'ml',
      component: 'GradientBoostingRegressor',
      config: {},
      inputs: { x: { from: 'n3', port: 'x_train' }, y: { from: 'n3', port: 'y_train' } },
    },
    {
      id: 'n5',
      plugin: 'ml',
      component: 'PredictModel',
      config: {},
      inputs: { model: { from: 'n4', port: 'model' }, x: { from: 'n3', port: 'x_test' } },
    },
    {
      id: 'n6',
      plugin: 'eval',
      component: 'EvaluateRegression',
      config: {},
      inputs: { y_true: { from: 'n3', port: 'y_test' }, y_pred: { from: 'n5', port: 'predictions' } },
    },
    {
      id: 'n7',
      plugin: 'dataio',
      component: 'SaveCSV',
      config: { path: '${workspace}/regression_out.csv' },
      inputs: { data: { from: 'n6', port: 'metrics' } },
    },
  ],
}

// 新到旧。刻意混进：1 条失败、1 条 v:2、1 条字段缺一半、1 条超长输出、
// 1 条未知状态、2 条坏行（没有 run_id / 时间解析不了）。
const MOCK_RUNS = [
  {
    v: 1,
    run_id: '20261204-160500-bb01',
    status: 'failed',
    started_at: '2026-12-04T16:05:00.120+08:00',
    duration_ms: 312.4,
    label: '数据源路径不存在',
    source: '<project>/flow.json',
    input: {
      env: {
        workspace: '<path>/20261204-160500-bb01',
        MODE: 'daily',
        API_TOKEN: '<redacted>',
        DB_PASSWORD: '<redacted>',
      },
    },
    output: {},
    errors: {
      n1: "FileNotFoundError: [Errno 2] No such file or directory: '<path>/data.csv'",
    },
    error: null,
    truncated: false,
  },
  {
    v: 1,
    run_id: '20261204-160300-aa02',
    status: 'ok',
    started_at: '2026-12-04T16:03:00.004+08:00',
    duration_ms: 8421.7,
    label: '日报生成',
    source: '<project>/flow.json',
    input: {
      env: { workspace: '<path>/20261204-160300-aa02', MODE: 'daily' },
    },
    output: {
      n6: { metrics: 'MSE=0.0042  RMSE=0.0648  MAE=0.0512  R²=0.9871  MAPE=3.21%' },
      n7: { table: 'DataFrame shape=(20, 3), columns=[date, sales, pred]' },
    },
    errors: {},
    error: null,
    truncated: false,
  },
  {
    v: 2,
    run_id: '20261204-160100-cc03',
    status: 'ok',
    started_at: '2026-12-04T16:01:00.000+08:00',
    duration_ms: 1200.2,
    label: '来自更新版本的记录',
    source: '<home>/proj/flow.json',
    input: { env: { workspace: '<path>/20261204-160100-cc03' } },
    output: { n7: { table: 'DataFrame shape=(20, 3), columns=[date, sales, pred]' } },
    errors: {},
    error: null,
    truncated: false,
    future_field: { 未识别的新字段: true },
  },
  {
    v: 1,
    run_id: '20261204-155900-aa04',
    status: 'ok',
    started_at: '2026-12-04T15:59:00.000+08:00',
    duration_ms: 6300,
    label: '超长输出（验证折叠）',
    source: '<project>/flow.json',
    input: {
      env: { workspace: '<path>/20261204-155900-aa04', MODE: 'batch', API_KEY: '<redacted>' },
    },
    output: { n7: { table: MOCK_LONG_PREVIEW } },
    errors: {},
    error: null,
    truncated: false,
  },
  {
    v: 1,
    run_id: '20261204-155700-hk05',
    status: 'ok',
    truncated: true,
  },
  {
    v: 1,
    run_id: '20261204-155500-zz06',
    status: 'timeout',
    started_at: '2026-12-04T15:55:00.000+08:00',
    duration_ms: 300000,
    label: '未知状态（不假装成功）',
    input: { env: {} },
    output: {},
    errors: {},
    error: '超过 RUN_TIMEOUT 被中止',
    truncated: false,
  },
  {
    v: 1,
    status: 'ok',
    started_at: '2026-12-04T15:50:00+08:00',
    duration_ms: 600.1,
    label: '坏行：没有 run_id',
    input: {},
    output: {},
    errors: {},
    error: null,
  },
  {
    v: 1,
    run_id: '20261204-154800-bt07',
    status: 'ok',
    started_at: '昨天下午',
    duration_ms: 400,
    label: '坏行：时间解析失败',
    input: {},
    output: {},
    errors: {},
    error: null,
  },
]
// ---- 路由 ---------------------------------------------------------------
// 一级是图列表（#/ 或无 hash），二级是详情页（#/g/<uuid>）。
// 进详情用 location.hash（pushState），所以刷新、浏览器后退都停在同一处；
// 「← 返回列表」用 pushState 把 hash 清掉，URL 上不留 #/。

// 平台的图 id 就是 UUID；#/g/<uuid> 以外的 hash 一律非法。
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/**
 * hash -> 路由（纯函数）：
 * - ''、'#'、'#/'、'#/graphs' -> 列表
 * - '#/g/<uuid>' -> 详情
 * - 其余 -> invalid（调用方清掉 hash 回落列表）
 */
function parseHash(hash) {
  const raw = typeof hash === 'string' ? hash : ''
  const text = raw.startsWith('#') ? raw.slice(1) : raw
  if (!text || text === '/' || text === '/graphs') return { view: 'list', uuid: '' }
  const match = /^\/g\/([^/]+)\/?$/.exec(text)
  if (match && UUID_RE.test(match[1])) return { view: 'detail', uuid: match[1] }
  return { view: 'invalid', uuid: '', raw: text }
}

/**
 * 列表条目有没有摘要字段（run / last_result / error 至少一个键）。
 * 缺了就显示中性占位，**不发任何额外请求**——兜底会一直活着，把「接口缺字段」
 * 伪装成「能用」，交付后悄悄退回 N 请求/轮。
 */
function hasSummaryFields(item) {
  if (!item || typeof item !== 'object' || Array.isArray(item)) return false
  return 'run' in item || 'last_result' in item || 'error' in item
}

/** 列表摘要归一：字段缺失不补值、不造 0，只标记 available。 */
function normalizeSummary(item) {
  const raw = item && typeof item === 'object' && !Array.isArray(item) ? item : {}
  const last = raw.last_result
  return {
    available: hasSummaryFields(raw),
    error: typeof raw.error === 'string' ? raw.error : '',
    last_result: last && typeof last === 'object' && !Array.isArray(last) ? last : null,
    run: normalizeRunState(raw.run),
  }
}

/** 列表 last_result 那一格：缺字段中性占位，null 说「尚未执行」，有值给成功/失败 + 耗时。 */
function listLastText(summary) {
  if (!summary || !summary.available) return '摘要不可用'
  const last = summary.last_result
  if (!last) return '尚未执行'
  const label = last.ok === true ? '成功' : last.ok === false ? '失败' : '最近执行'
  const duration = numberOrNull(last.duration_ms)
  return duration === null ? label : `${label} · ${formatDuration(duration)}`
}

/**
 * 列表 run 那一格要显示什么：running 由调用方拼实时数字，timeout 走琥珀那句，
 * 认不出的 state 原样写；ended / failed / idle 不在列表重复说（last_result 已经写了）。
 */
function listRunText(summary) {
  const run = summary && summary.run ? summary.run : normalizeRunState(null)
  if (run.state === 'timeout') return { text: timeoutNoticeText(run), tone: 'timeout' }
  if (!summary || !summary.available) return null
  if (!run.known && run.state !== 'idle') return { text: run.state, tone: 'neutral' }
  return null
}

/**
 * 轮询间隔（纯函数）：只看 run.state——运行中 2 秒，其余 10 秒。
 * 列表与详情同一个口径：字段缺失时 run 就是 idle，自然走 10 秒，不为缺字段加分支。
 * runningCount 是本页自己发起、还没回来的执行数。
 */
function pollDelayForRunStates(runStates, runningCount = 0) {
  if (typeof runningCount === 'number' && runningCount > 0) return POLL_FAST_MS
  if (Array.isArray(runStates) && runStates.some((state) => state === 'running')) {
    return POLL_FAST_MS
  }
  return POLL_IDLE_MS
}

// ---- 页面 ---------------------------------------------------------------

function boot() {
  const $ = (id) => document.getElementById(id)
  const SVG_NS = 'http://www.w3.org/2000/svg'
  const baseTitle = document.title

  const mock = {
    runs: flagOn('mock-runs'),
    flow: flagOn('mock-flow'),
    run: mockRunMode(), // '' = 关；否则 idle|running|ended|failed|timeout
    nos: flagOn('mock-nos'), // true = 合成的 timeout run 故意不带 timeout_s，用来演示退化文案
    runT0: Date.now(),
  }

  const state = {
    route: { view: 'list', uuid: '' },
    graphs: [], // GET /api/graphs 的原始条目
    summaries: new Map(), // uuid -> { available, error, last_result, run }（run 已归一）
    runAnchors: new Map(), // uuid -> { elapsed, at }：running 的本地时钟锚点，用于 1 秒平滑递增
    rows: new Map(), // uuid -> 列表行视图（DOM 引用），刷新时就地更新不重建
    running: new Set(), // 本页面正在执行的 uuid
    timer: 0,
    refreshing: false,
    // ---- 二级页（同时只有一张图） ----
    detail: { uuid: '', status: 'idle', message: '', data: null },
    flows: new Map(), // uuid -> { status, flow }（进页面/手动刷新时拉一次）
    runs: new Map(), // uuid -> { status, items, message, hasMore, gone }
    openRuns: new Map(), // uuid -> 展开着的那条运行记录的 key（轮询冲刷不掉的唯一来源）
    runNodes: new Map(), // key -> { wrap, row, collapse, detail, item, key }：keyed 复用
    runDetails: new Map(), // `${uuid}|${runId}` -> { status, run, message }
    expandedText: new Set(), // 展开了全文的端口预览 key
    scroll: { win: 0, preview: 0 }, // 二级页的滚动位置（列表页另外存 listScroll）
    listScroll: 0,
    lastRun: null, // { uuid, seq, result? | failure?{text,tone} }：本页最近一次执行的结果或失败标记
    lastRunSeq: 0,
    resultKey: '',
    detailListRefreshed: new Set(), // 已顺手刷过一级列表的「已删」uuid
    noticeTone: '',
    noticeText: '',
    noticeTimer: 0,
  }

  // -- 开关 --------------------------------------------------------------
  /** `?mock-runs=1` / `?mock-flow=1`，也认 localStorage 同名键；默认关闭。 */
  function flagOn(name) {
    try {
      const value = new URLSearchParams(window.location.search).get(name)
      if (value === '1' || value === 'true') return true
      if (value === '0' || value === 'false') return false
      const stored = window.localStorage.getItem(name)
      return stored === '1' || stored === 'true'
    } catch {
      return false
    }
  }

  /**
   * `?mock-run=running|timeout|failed|ended|idle`，也认 localStorage['wfplatform.mockRun']。
   * 默认关：认不出的值就当没开，宁可少 mock 不可乱 mock。
   */
  function mockRunMode() {
    let value = ''
    try {
      const query = new URLSearchParams(window.location.search).get('mock-run')
      const stored = window.localStorage.getItem('wfplatform.mockRun')
      value = query !== null && query !== undefined ? query : stored !== null ? stored : ''
    } catch {
      value = ''
    }
    const text = String(value || '').trim().toLowerCase()
    if (text === '1' || text === 'true') return 'running'
    return RUN_STATES.includes(text) ? text : ''
  }

  /**
   * mock 的 run 值（只用于详情页的状态条演示）：running 的 elapsed_ms 跟真实时间走，
   * 两次 2 秒采样能看出在长大；peak_rss_mb 在 80~90 之间小幅波动（只为演示，真实值一律从接口来）。
   * timeout 带 timeout_s: MOCK_TIMEOUT_S；加 ?mock-nos=1 则故意不给，验证缺失时退化成不带秒数。
   */
  function mockRunPayload() {
    const elapsed = Date.now() - mock.runT0
    const started = new Date(mock.runT0).toISOString()
    switch (mock.run) {
      case 'running':
        return {
          state: 'running',
          started_at: started,
          elapsed_ms: 1200 + elapsed,
          pid: 43210,
          cpu_ms: 900 + elapsed,
          peak_rss_mb: Math.round((85 + 5 * Math.sin(elapsed / 1700)) * 10) / 10,
          timeout_s: null,
        }
      case 'timeout':
        return {
          state: 'timeout',
          started_at: started,
          elapsed_ms: 300000,
          pid: 43211,
          cpu_ms: 121340,
          peak_rss_mb: 512.4,
          timeout_s: mock.nos ? null : MOCK_TIMEOUT_S,
        }
      case 'failed':
        return {
          state: 'failed',
          started_at: started,
          elapsed_ms: 312.4,
          pid: 43212,
          cpu_ms: 240.5,
          peak_rss_mb: 96.3,
          timeout_s: null,
        }
      case 'ended':
        return {
          state: 'ended',
          started_at: started,
          elapsed_ms: 8421.7,
          pid: 43213,
          cpu_ms: 5120.2,
          peak_rss_mb: 88.2,
          timeout_s: null,
        }
      default:
        return {
          state: 'idle',
          started_at: null,
          elapsed_ms: null,
          pid: null,
          cpu_ms: null,
          peak_rss_mb: null,
          timeout_s: null,
        }
    }
  }

  function renderMockBanner() {
    const parts = []
    if (mock.runs) parts.push('运行记录')
    if (mock.flow) parts.push('图定义')
    if (mock.run) parts.push(`详情页运行状态（${mock.run}）`)
    const box = $('mock-banner')
    box.hidden = parts.length === 0
    box.textContent = parts.length
      ? `MOCK 数据：${parts.join(' / ')}来自页面内置假数据，不是真实运行结果。` +
        '开关：?mock-runs=1 / ?mock-flow=1 / ?mock-run=running|timeout|failed|ended|idle（只影响详情页）'
      : ''
  }

  // -- HTTP --------------------------------------------------------------
  // 默认 15 秒超时；run / init 这类长任务显式传 timeout: 0 关闭超时。
  // request() 从不抛异常，交给调用方决定怎么降级；api() 保持原来的「失败即抛」口径。
  async function request(path, options = {}) {
    const { timeout = 15000, ...rest } = options
    const controller = new AbortController()
    const timer = timeout > 0 ? window.setTimeout(() => controller.abort(), timeout) : 0
    let response
    try {
      response = await fetch(path, { ...rest, signal: controller.signal })
    } catch (err) {
      return {
        ok: false,
        status: 0,
        payload: null,
        error: err && err.name === 'AbortError' ? '请求超时' : `无法连接平台（${err.message}）`,
      }
    } finally {
      window.clearTimeout(timer)
    }
    const text = await response.text()
    let payload = null
    if (text) {
      try {
        payload = JSON.parse(text)
      } catch {
        return { ok: false, status: response.status, payload: null, error: `响应不是 JSON（HTTP ${response.status}）` }
      }
    }
    return { ok: response.ok, status: response.status, payload, error: '' }
  }

  async function api(path, options = {}) {
    const result = await request(path, options)
    if (!result.ok) {
      const reason = (result.payload && result.payload.error) || `HTTP ${result.status}`
      const error = new Error(result.error || reason)
      // 只给调用方判断用：HTTP 状态 + 响应体里的机器可读分类码（例如 run_timeout）。
      // 文案不变，也绝不去解析 error 文本。
      error.status = result.status
      error.code = result.payload && typeof result.payload.code === 'string' ? result.payload.code : ''
      throw error
    }
    return result.payload
  }

  /** 非 2xx / ok:false 一律折成一句人话，用于空态说明（不报红）。 */
  function explainFailure(result) {
    if (result.error) return result.error
    const payload = result.payload
    if (payload && typeof payload === 'object' && typeof payload.error === 'string') {
      return payload.error
    }
    return result.status ? `HTTP ${result.status}` : '请求失败'
  }

  // -- 小工具 ------------------------------------------------------------
  function el(tag, className, text) {
    const node = document.createElement(tag)
    if (className) node.className = className
    if (text !== undefined) node.textContent = text
    return node
  }

  function button(label, onClick, className) {
    const node = el('button', `btn ${className || ''}`.trim(), label)
    node.type = 'button'
    node.addEventListener('click', onClick)
    return node
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag)
    for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, String(value))
    return node
  }

  function notify(tone, text) {
    if (state.noticeTone === tone && state.noticeText === text) return
    state.noticeTone = tone
    state.noticeText = text
    const box = $('notice')
    box.textContent = text
    box.className = `notice ${tone}`
    box.hidden = !text
    window.clearTimeout(state.noticeTimer)
    if (tone === 'success') {
      state.noticeTimer = window.setTimeout(() => notify('', ''), 4000)
    }
  }

  /**
   * 复制文本：优先 clipboard API；非平安上下文（局域网 IP 打开就是这样）没有它，
   * 或它被浏览器拒了，就退回隐藏 textarea + execCommand，返回到底复制成没成。
   */
  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // 继续走兜底
    }
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.position = 'fixed'
    area.style.top = '-1000px'
    document.body.append(area)
    area.select()
    let copied = false
    try {
      copied = document.execCommand('copy')
    } catch {
      copied = false
    }
    area.remove()
    return copied
  }

  async function copyUuid(uuid) {
    if (!uuid) return
    const copied = await copyText(uuid)
    notify(copied ? 'success' : 'error', copied ? 'UUID 已复制' : '复制失败，请手动选中 UUID')
  }

  // -- 路由 --------------------------------------------------------------
  function enterDetail(uuid) {
    if (state.detail.uuid !== uuid) {
      resetDetailCaches()
      state.detail = { uuid, status: 'loading', message: '', data: null }
      state.scroll = { win: 0, preview: 0 }
      renderDetail()
      renderRuns()
      loadFlow(uuid)
      loadRuns(uuid, { reset: true })
    }
    document.title = detailTitle()
    // 进页面：焦点移到标题（读屏从头念起），从浏览器后退回来也一样
    const title = $('detail-title')
    if (title) title.focus({ preventScroll: true })
  }

  function leaveDetail() {
    if (state.detail.uuid) state.detail = { uuid: '', status: 'idle', message: '', data: null }
    document.title = baseTitle
    window.scrollTo(0, state.listScroll || 0)
  }

  function applyRoute() {
    const parsed = parseHash(window.location.hash)
    if (parsed.view === 'invalid') {
      // 非法 hash（不是 uuid）：清掉，回落列表
      history.replaceState(null, '', window.location.pathname + window.location.search)
      state.route = { view: 'list', uuid: '' }
    } else {
      state.route = { view: parsed.view, uuid: parsed.uuid || '' }
    }
    const isDetail = state.route.view === 'detail'
    $('list-view').hidden = isDetail
    $('detail-view').hidden = !isDetail
    $('stats').hidden = isDetail
    if (isDetail) enterDetail(state.route.uuid)
    else leaveDetail()
  }

  /** 进二级：写 hash（pushState，于是刷新与后退都停在这张图）。 */
  function openDetail(uuid) {
    state.listScroll = window.scrollY
    window.location.hash = `#/g/${uuid}`
  }

  /** 回一级：清 hash（不留 '#/'），不新增历史里的一条空记录。 */
  function backToList() {
    if (window.location.hash) {
      history.pushState(null, '', window.location.pathname + window.location.search)
    }
    applyRoute()
    refresh()
    schedule()
  }

  function detailTitle() {
    const data = state.detail.data
    if (data && data.name) return data.name
    const graph = state.graphs.find((item) => item && item.uuid === state.detail.uuid)
    if (graph && graph.name) return graph.name
    return state.detail.uuid || baseTitle
  }

  function resetDetailCaches() {
    state.flows.clear()
    state.runs.clear()
    state.openRuns.clear()
    state.runNodes.clear()
    state.runDetails.clear()
    state.expandedText.clear()
    state.scroll = { win: 0, preview: 0 }
    const prev = state.detail && state.detail.uuid
    if (prev) state.runAnchors.delete(prev)
    state.resultKey = ''
  }

  // -- 取数 --------------------------------------------------------------
  /** 本轮真实的轮询间隔：run.state 从摘要 / 详情里取，纯函数本身不认识 DOM。 */
  function pollNow() {
    if (state.route.view === 'detail') {
      const data = state.detail.data
      return pollDelayForRunStates([data && data.run ? data.run.state : 'idle'], state.running.size)
    }
    const runStates = []
    for (const summary of state.summaries.values()) {
      if (summary && summary.run && typeof summary.run.state === 'string') runStates.push(summary.run.state)
    }
    return pollDelayForRunStates(runStates, state.running.size)
  }

  function schedule() {
    window.clearTimeout(state.timer)
    // 已删的图没有可轮询的东西：停表，等用户点重试或回列表
    if (state.route.view === 'detail' && state.detail.status === 'gone') return
    // 页面在后台时不发请求，也不必每 2 秒醒一次
    const delay = document.hidden ? POLL_IDLE_MS : pollNow()
    state.timer = window.setTimeout(async () => {
      if (document.hidden) {
        schedule()
        return
      }
      await refresh()
    }, delay)
  }

  /** 一次刷新 = 一轮请求：列表页只打 /api/graphs，详情页只打这一张图的详情。 */
  async function refresh() {
    if (state.route.view === 'detail') return refreshDetail()
    return refreshList()
  }

  async function refreshList() {
    if (state.refreshing) return
    state.refreshing = true
    $('refresh').disabled = true
    try {
      const list = await api('/api/graphs')
      state.graphs = Array.isArray(list) ? list : []
      loadSummaries(state.graphs)
      $('loading').hidden = true
      renderList()
      if (state.noticeText.startsWith('刷新失败')) notify('', '')
    } catch (err) {
      notify('error', `刷新失败：${err.message}`)
    } finally {
      state.refreshing = false
      $('refresh').disabled = false
      schedule()
    }
  }

  /**
   * 列表摘要只从这一个响应里取（后端契约：每条七键全带，没数据给 null）。
   * 缺字段就是缺，显示中性占位「摘要不可用」，绝不逐图补请求；run 在这里归一
   * （缺失/形状不对 -> idle）。列表不再有任何 mock：真接口就是唯一数据源。
   */
  function loadSummaries(list) {
    const next = new Map()
    for (const graph of list) {
      if (!graph || typeof graph.uuid !== 'string') continue
      next.set(graph.uuid, normalizeSummary(graph))
    }
    state.summaries = next
    syncRunAnchors()
  }

  /** 已删视图顺手刷一次一级列表（一轮一个请求，就这一次，不成轮询）；失败静默。 */
  async function refreshListQuietly() {
    try {
      const list = await api('/api/graphs')
      state.graphs = Array.isArray(list) ? list : []
      loadSummaries(state.graphs)
      if (state.route.view === 'list') renderList()
    } catch {
      // 静默：已删视图的文案不该被第二个错误盖掉
    }
  }

  function normalizeDetail(body) {
    const raw = body && typeof body === 'object' && !Array.isArray(body) ? body : {}
    const last = raw.last_result
    return {
      uuid: typeof raw.uuid === 'string' && raw.uuid ? raw.uuid : state.detail.uuid,
      name: typeof raw.name === 'string' ? raw.name : '',
      created_at: typeof raw.created_at === 'string' ? raw.created_at : '',
      status: typeof raw.status === 'string' ? raw.status : '',
      error: typeof raw.error === 'string' ? raw.error : '',
      last_result: last && typeof last === 'object' && !Array.isArray(last) ? last : null,
      run: normalizeRunState(mock.run ? mockRunPayload() : raw.run),
    }
  }

  async function refreshDetail() {
    const uuid = state.detail.uuid
    if (!uuid || state.refreshing) return
    state.refreshing = true
    $('refresh').disabled = true
    try {
      const result = await request(`/api/graphs/${uuid}`)
      if (result.ok) {
        state.detail = { uuid, status: 'ready', message: '', data: normalizeDetail(result.payload) }
        syncRunAnchors()
        document.title = detailTitle()
        renderDetail()
      } else if (result.status === 404) {
        setDetailGone(uuid)
      } else if (state.detail.data) {
        // 已经有数据：这一轮读失败当瞬时故障，保留上一份，下一轮接着试（不整页翻红）
      } else {
        state.detail = { uuid, status: 'failed', message: explainFailure(result), data: null }
        renderDetail()
      }
      if (state.noticeText.startsWith('刷新失败')) notify('', '')
    } catch (err) {
      notify('error', `刷新失败：${err.message}`)
    } finally {
      state.refreshing = false
      $('refresh').disabled = false
      schedule()
    }
  }

  /** 图不在了（详情或 /runs 回 404）：整页切「已删」，并顺手刷一次一级列表。 */
  function setDetailGone(uuid) {
    if (state.detail.uuid !== uuid) return
    state.detail = { uuid, status: 'gone', message: '', data: null }
    document.title = `图不存在或已被删除 · ${baseTitle}`
    renderDetail()
    state.runNodes.clear()
    window.clearTimeout(state.timer)
    if (!state.detailListRefreshed.has(uuid)) {
      state.detailListRefreshed.add(uuid)
      refreshListQuietly()
    }
  }

  /**
   * 每次轮询用新的 elapsed_ms 重新校准本地锚点（允许向前补，不允许倒退），
   * 两次轮询之间靠 1 秒跳一次的 setInterval 平滑递增。
   */
  function syncRunAnchors() {
    const now = Date.now()
    const runs = new Map()
    if (state.route.view === 'detail') {
      const data = state.detail.data
      if (data && data.run) runs.set(state.detail.uuid, data.run)
    } else {
      for (const [uuid, summary] of state.summaries) {
        if (summary && summary.run) runs.set(uuid, summary.run)
      }
    }
    for (const [uuid, run] of runs) {
      if (!run || run.state !== 'running') {
        state.runAnchors.delete(uuid)
        continue
      }
      const previous = state.runAnchors.get(uuid) || null
      const value = smoothElapsed(run.elapsed_ms, previous, now, previous ? previous.elapsed : null)
      state.runAnchors.set(uuid, { elapsed: value, at: now })
    }
  }

  /** running 的当前显示时长：锚点 + 本地时钟增量，不倒退。 */
  function liveElapsed(uuid, run) {
    const anchor = state.runAnchors.get(uuid) || null
    if (anchor && anchor.elapsed !== null && anchor.elapsed !== undefined) {
      return smoothElapsed(anchor.elapsed, anchor, Date.now(), anchor.elapsed)
    }
    return numberOrNull(run && run.elapsed_ms)
  }

  /** running 那一格的实时文字：正在跑 · 2.1 s · 84 MB（取不到的段不显示，不补 0）。 */
  function liveRunText(uuid, run) {
    const parts = ['正在跑']
    const elapsed = liveElapsed(uuid, run)
    if (elapsed !== null) parts.push(formatDuration(elapsed))
    const memory = formatMemory(run.peak_rss_mb)
    if (memory) parts.push(memory)
    return parts.join(' · ')
  }

  /** 1 秒一跳：只改运行中那几格的数字，不重建 DOM（展开与滚动不受影响）。 */
  function tickRuns() {
    if (document.hidden) return
    for (const view of state.rows.values()) {
      const summary = state.summaries.get(view.uuid)
      const run = summary && summary.run
      if (!run || run.state !== 'running') continue
      view.runText.textContent = liveRunText(view.uuid, run)
    }
    if (state.route.view !== 'detail') return
    const data = state.detail.data
    const run = data && data.run
    if (!run || run.state !== 'running') return
    $('detail-run-text').textContent = liveRunText(state.detail.uuid, run)
  }

  // -- 一级：列表渲染 ----------------------------------------------------
  function renderList() {
    renderStats()
    const list = $('graphs')
    const alive = new Set()
    let index = 0
    for (const graph of state.graphs) {
      if (!graph || typeof graph.uuid !== 'string') continue
      alive.add(graph.uuid)
      const view = state.rows.get(graph.uuid) || createRow(graph.uuid)
      updateRow(view, graph)
      // 只在位置不对时才移动节点：整块重建会把滚动位置清零
      if (list.children[index] !== view.el) list.insertBefore(view.el, list.children[index] || null)
      index += 1
    }
    for (const [uuid, view] of state.rows) {
      if (alive.has(uuid)) continue
      view.el.remove()
      state.rows.delete(uuid)
    }
    while (list.children.length > index) list.children[index].remove()
    const empty = state.graphs.length === 0
    list.hidden = empty
    $('empty').hidden = !empty
  }

  function renderStats() {
    const total = state.graphs.length
    const ready = state.graphs.filter((graph) => graph.status === 'ready').length
    const errors = state.graphs.filter((graph) => graph.status === 'error').length
    // 待初始化与初始化中分开：徽标本来就是两个词，stats 不能混着写
    const pending = state.graphs.filter((graph) => graph.status === 'pending').length
    const initializing = state.graphs.filter((graph) => graph.status === 'initializing').length
    // 运行中：后端 run.state 与本页正在执行取并集（同一张图只算一次）
    const running = new Set(state.running)
    for (const [uuid, summary] of state.summaries) {
      if (summary && summary.run && summary.run.state === 'running') running.add(uuid)
    }
    const parts = [`共 ${total} 张`, `就绪 ${ready}`, `错误 ${errors}`]
    if (pending) parts.push(`待初始化 ${pending}`)
    if (initializing) parts.push(`初始化中 ${initializing}`)
    if (running.size) parts.push(`运行中 ${running.size}`)
    $('stats').textContent = parts.join(' · ')
  }

  /** 列表行 DOM 只建一次；之后刷新只改文字与状态。整行可点、可聚焦（Enter/Space 进详情）。 */
  function createRow(uuid) {
    const el0 = $('row-template').content.firstElementChild.cloneNode(true)
    const q = (selector) => el0.querySelector(selector)
    const view = {
      uuid,
      el: el0,
      name: q('.graph-name'),
      badge: q('.row-badge'),
      last: q('.row-last'),
      run: q('.row-run'),
      runText: q('.row-run-text'),
      uuidCode: q('.uuid'),
      error: q('.row-error'),
    }
    view.uuidCode.textContent = uuid
    el0.setAttribute('aria-label', `详情：${uuid}`)
    const open = () => openDetail(uuid)
    el0.addEventListener('click', open)
    el0.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ' && event.key !== 'Spacebar') return
      event.preventDefault()
      open()
    })
    state.rows.set(uuid, view)
    return view
  }

  function updateRow(view, graph) {
    const summary = state.summaries.get(graph.uuid) || null
    const run = (summary && summary.run) || normalizeRunState(null)
    const localRunning = state.running.has(graph.uuid)
    const running = localRunning || run.state === 'running'
    const info = running ? { label: '执行中', tone: 'busy' } : statusInfo(graph.status)

    view.name.textContent = graph.name || '(未命名)'
    view.badge.className = `badge row-badge badge-tone-${info.tone}`
    view.badge.textContent = info.label
    view.uuidCode.textContent = graph.uuid
    elText(view.last, listLastText(summary))

    // run 那一格：running 实时数字 / timeout 琥珀那句 / idle 不显示
    const runText = listRunText(summary)
    view.run.hidden = !running && !runText
    view.run.className = running ? 'row-run is-busy' : runText && runText.tone === 'timeout' ? 'row-run is-timeout' : 'row-run'
    view.runText.textContent = running
      ? liveRunText(graph.uuid, run)
      : runText
        ? runText.text
        : ''

    // error 只认 status=='error' 的原文；超时是被中止，不着红色
    const timedOut = run.state === 'timeout'
    const error = summary && summary.error ? summary.error : ''
    const showError = graph.status === 'error' && Boolean(error)
    view.error.hidden = !showError
    view.error.textContent = error
    view.error.classList.toggle('is-timeout', timedOut)
    view.el.classList.toggle('is-error', graph.status === 'error' && !timedOut)
    view.el.classList.toggle('is-timeout', timedOut)
    view.el.setAttribute('aria-label', `详情：${graph.name || '(未命名)'}`)
  }

  function elText(node, text) {
    if (node.textContent !== text) node.textContent = text
  }

  // -- 二级：详情页渲染 ------------------------------------------------
  function renderDetail() {
    const detail = state.detail
    const gone = detail.status === 'gone'
    const failed = detail.status === 'failed'
    $('detail-gone').hidden = !gone
    $('detail-failed').hidden = !failed
    $('detail-body').hidden = gone || failed
    if (failed) $('detail-failed-message').textContent = detail.message || '读取详情失败。'
    if (gone || failed) {
      // 这两种视图没有状态条：别把上一个 uuid 的标题/按钮留在上面
      state.runNodes.clear()
      return
    }

    const uuid = detail.uuid
    const data = detail.data
    const run = (data && data.run) || normalizeRunState(null)
    const localRunning = state.running.has(uuid)
    const running = localRunning || run.state === 'running'
    const status = data ? data.status : ''
    const info = running
      ? { label: '执行中', tone: 'busy' }
      : data
        ? statusInfo(status)
        : { label: '加载中', tone: 'neutral' }

    $('detail-title').textContent = (data && data.name) || detailTitle()
    const badge = $('detail-badge')
    badge.className = `badge detail-badge badge-tone-${info.tone}`
    badge.textContent = info.label
    $('detail-uuid').textContent = uuid
    $('detail-created').textContent = formatTime(data && data.created_at)

    renderDetailRun(uuid, run)

    const timedOut = run.state === 'timeout'
    const error = data && data.error ? data.error : ''
    const errorBox = $('detail-error')
    errorBox.hidden = !error
    errorBox.textContent = error
    errorBox.classList.toggle('is-timeout', timedOut)

    // 运行中禁用（后台本来就按图串行，这是防误操作）；禁用必须说清原因
    const busyTitle = localRunning
      ? '正在执行中（本页发起），结束后可用'
      : '正在执行中（另一个客户端发起），结束后可用'
    const runBtn = $('detail-run-btn')
    const reinitBtn = $('detail-reinit-btn')
    const removeBtn = $('detail-remove-btn')
    runBtn.disabled = running
    removeBtn.disabled = running
    reinitBtn.hidden = status !== 'error'
    reinitBtn.disabled = running
    runBtn.title = running ? busyTitle : '执行这张图'
    removeBtn.title = running ? busyTitle : '删除这张图'
    reinitBtn.title = running ? busyTitle : '重新初始化这张图'

    // 运行记录为空时的空态文案跟运行态走；只改这一行文字，不重建列表（展开与滚动不受影响）
    const runsEmptyNote = $('detail-runs').querySelector('.runs-empty-note')
    if (runsEmptyNote) runsEmptyNote.textContent = runsEmptyText(run.state)

    renderResult(data)
  }

  /**
   * 状态条里的运行状态：
   * - running：● 正在跑 · 2.1 s · 84 MB（1 秒一跳，接口给的内存取不到就不显示那一段）
   * - timeout：琥珀虚线「执行超时，已中止（上限 N 秒）」，timeout_s 缺失就不带括号
   * - failed：红色「执行失败」
   * - ended / idle：不显示（成功与否看 last_result 与本页执行结果）
   */
  function renderDetailRun(uuid, run) {
    const box = $('detail-run')
    const dot = $('detail-run-dot')
    const text = $('detail-run-text')
    box.className = 'run-state'
    if (run.state === 'running') {
      box.hidden = false
      box.classList.add('is-busy')
      dot.hidden = false
      text.textContent = liveRunText(uuid, run)
      return
    }
    dot.hidden = true
    if (run.state === 'timeout') {
      box.hidden = false
      box.classList.add('is-timeout')
      text.textContent = timeoutNoticeText(run)
      return
    }
    if (run.state === 'failed') {
      box.hidden = false
      box.classList.add('is-fail')
      text.textContent = '执行失败'
      return
    }
    box.hidden = true
    text.textContent = ''
  }

  function saveScroll() {
    state.scroll.win = window.scrollY
    const preview = $('detail-preview')
    if (preview) state.scroll.preview = preview.scrollTop
  }

  /** 重建二级页内容后把滚动位置放回去（重建会把它清零）。 */
  function restoreScroll() {
    const record = state.scroll
    if (!record) return
    window.requestAnimationFrame(() => {
      const preview = $('detail-preview')
      if (preview && typeof record.preview === 'number') preview.scrollTop = record.preview
      if (typeof record.win === 'number') window.scrollTo(0, record.win)
    })
  }

  // -- 图预览（只读，从不回写图定义） ------------------------------------
  // 进页面、手动刷新时拉一次；不随 2 秒轮询重复拉。
  async function loadFlow(uuid) {
    const record = state.flows.get(uuid) || {}
    if (record.status === 'loading') return
    state.flows.set(uuid, { status: 'loading', flow: record.flow || null })
    renderPreview(uuid)

    if (mock.flow) {
      state.flows.set(uuid, { status: 'ready', flow: MOCK_FLOW })
      renderPreview(uuid)
      return
    }

    const result = await request(`/api/graphs/${uuid}/flow`)
    if (!result.ok) {
      // 详情已经 200 证明图在：flow.json 缺失只是定义不全，仍是「暂无图定义」，
      // 绝不推广成「已删」（哪怕这里也是 404）。
      state.flows.set(uuid, { status: 'empty', flow: null })
    } else {
      const body = result.payload
      const flow = body && typeof body === 'object' && !Array.isArray(body) ? body : null
      state.flows.set(uuid, flow ? { status: 'ready', flow } : { status: 'empty', flow: null })
    }
    renderPreview(uuid)
  }

  function renderPreview(uuid) {
    if (state.detail.uuid !== uuid) return
    const preview = $('detail-preview')
    const hint = $('detail-preview-hint')
    const record = state.flows.get(uuid) || { status: 'idle', flow: null }
    preview.replaceChildren()
    hint.hidden = true
    hint.textContent = ''

    if (!record.flow) {
      preview.append(
        el('p', 'empty small', record.status === 'loading' ? '正在读取图定义…' : '暂无图定义，无法画预览'),
      )
      return
    }

    const graph = flowToGraph(record.flow)
    if (!graph.nodes.length) {
      preview.append(el('p', 'empty small', '图定义里没有节点，无法画预览。'))
      return
    }
    preview.append(buildFlowSvg(graph, `flow-arrow-${uuid}`))
    const notes = [`${graph.nodes.length} 个节点 · ${graph.terminals} 个末端节点 · 只读预览`]
    if (graph.skipped) notes.push(`已忽略 ${graph.skipped} 条无法识别的连线（自环或来源不存在）`)
    hint.hidden = false
    hint.textContent = notes.join(' · ')
    restoreScroll()
  }

  function buildFlowSvg(graph, arrowId) {
    const svg = svgEl('svg', {
      viewBox: `0 0 ${graph.width} ${graph.height}`,
      width: graph.width,
      height: graph.height,
      role: 'img',
      'aria-label': `图定义预览：${graph.nodes.length} 个节点`,
    })
    const defs = svgEl('defs')
    const marker = svgEl('marker', {
      id: arrowId,
      viewBox: '0 0 8 8',
      refX: 7,
      refY: 4,
      markerWidth: 7,
      markerHeight: 7,
      orient: 'auto-start-reverse',
      markerUnits: 'userSpaceOnUse',
    })
    const arrow = svgEl('path', { d: 'M0,0 L8,4 L0,8 z', class: 'flow-arrow' })
    marker.append(arrow)
    defs.append(marker)
    svg.append(defs)

    const half = FLOW_LAYOUT.nodeH / 2
    for (const edge of graph.edges) {
      if (!edge.from || !edge.to) continue
      const x1 = edge.from.x + FLOW_LAYOUT.nodeW
      const y1 = edge.from.y + half
      const x2 = edge.to.x
      const y2 = edge.to.y + half
      const bend = Math.max(24, Math.abs(x2 - x1) / 2)
      const path = svgEl('path', {
        class: 'flow-edge',
        d: `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`,
        'marker-end': `url(#${arrowId})`,
      })
      svg.append(path)
    }

    for (const node of graph.nodes) {
      const box = svgEl('g')
      box.append(
        svgEl('rect', {
          x: node.x,
          y: node.y,
          width: FLOW_LAYOUT.nodeW,
          height: FLOW_LAYOUT.nodeH,
          rx: 8,
          class: node.terminal ? 'flow-node-box is-terminal' : 'flow-node-box',
        }),
      )
      const idLabel = svgEl('text', {
        x: node.x + 10,
        y: node.y + 19,
        class: 'flow-node-id',
      })
      idLabel.textContent = clipText(node.id, node.terminal ? 14 : 20)
      box.append(idLabel)
      const compLabel = svgEl('text', {
        x: node.x + 10,
        y: node.y + 34,
        class: 'flow-node-comp',
      })
      compLabel.textContent = clipText(node.subtitle || '—', node.terminal ? 20 : 26)
      box.append(compLabel)
      if (node.terminal) {
        const tagX = node.x + FLOW_LAYOUT.nodeW - 42
        box.append(
          svgEl('rect', {
            x: tagX,
            y: node.y + 8,
            width: 34,
            height: 14,
            rx: 7,
            class: 'flow-tag-box',
          }),
        )
        const tag = svgEl('text', {
          x: tagX + 17,
          y: node.y + 18,
          class: 'flow-tag',
          'text-anchor': 'middle',
        })
        tag.textContent = '末端'
        box.append(tag)
      }
      svg.append(box)
    }
    return svg
  }

  // -- 运行记录 ----------------------------------------------------------
  async function loadRuns(uuid, options = {}) {
    const reset = options.reset === true
    const before = typeof options.before === 'string' ? options.before : ''
    const record =
      state.runs.get(uuid) || { status: 'idle', items: [], message: '', hasMore: false, gone: false }
    if (record.status === 'loading') return
    state.runs.set(uuid, { ...record, status: 'loading', message: '' })
    renderRuns()

    let page
    if (mock.runs) {
      page = mockRunsPage(before)
    } else {
      page = await fetchRunsPage(uuid, before)
    }

    if (state.detail.uuid !== uuid) return
    if (!page.ok) {
      // /runs 的 404 就是「图已经没了」，整页切已删；其它失败只降级记录区。
      if (page.gone) {
        setDetailGone(uuid)
        return
      }
      state.runs.set(uuid, {
        status: 'unavailable',
        items: reset ? [] : record.items,
        message: page.message,
        gone: false,
        hasMore: false,
      })
    } else {
      state.runs.set(uuid, {
        status: 'ready',
        items: !before ? page.items : record.items.concat(page.items),
        message: '',
        hasMore: page.items.length >= RUNS_PAGE,
        gone: false,
      })
    }
    renderRuns()
  }

  async function fetchRunsPage(uuid, before) {
    const query = before
      ? `?limit=${RUNS_PAGE}&before=${encodeURIComponent(before)}`
      : `?limit=${RUNS_PAGE}`
    const result = await request(`/api/graphs/${uuid}/runs${query}`)
    if (!result.ok) {
      // 只看 HTTP 状态：404 = 图没了，其它一律「读取运行记录失败」
      return { ok: false, message: explainFailure(result), gone: result.status === 404 }
    }
    const body = result.payload
    if (body && typeof body === 'object' && !Array.isArray(body) && body.ok === false) {
      return { ok: false, message: String(body.error || '接口返回 ok:false'), gone: false }
    }
    // 成功体是裸数组；顺带容忍 {runs:[...]} 信封，避免接口先按老形状上线
    const list = Array.isArray(body) ? body : body && Array.isArray(body.runs) ? body.runs : null
    if (!list) return { ok: false, message: '接口返回的不是运行记录数组', gone: false }
    return { ok: true, items: list.map(normalizeRunSummary) }
  }

  function mockRunsPage(before) {
    const summaries = MOCK_RUNS.map((run) => ({
      run_id: run.run_id,
      status: run.status,
      started_at: run.started_at,
      duration_ms: run.duration_ms,
      label: run.label,
    }))
    if (!before) return { ok: true, items: summaries.map(normalizeRunSummary) }
    const index = summaries.findIndex((item) => item.run_id === before)
    if (index < 0) return { ok: true, items: [] }
    return { ok: true, items: summaries.slice(index + 1).map(normalizeRunSummary) }
  }

  /** 一条摘要的签名：字段没变就不重建那一行（展开状态与 DOM 都原地保留）。 */
  function runSignature(item) {
    return [item.runId, item.status, item.startedText, item.duration, item.label, item.readable, item.reason].join('|')
  }

  /**
   * 运行记录区：keyed 更新。
   * 结构态（加载中 / 空 / 读取失败）与表格态互斥；表格态按 run_id 复用节点，
   * 只在内容真的变了的时候重建那一行，所以 2 秒轮询不会冲掉展开的记录与滚动位置。
   */
  function renderRuns() {
    const uuid = state.detail.uuid
    if (!uuid || state.detail.status === 'gone' || state.detail.status === 'failed') return
    const container = $('detail-runs')
    const record =
      state.runs.get(uuid) || { status: 'idle', items: [], message: '', hasMore: false, gone: false }
    const hint = $('detail-runs-hint')
    hint.textContent = ''

    if (record.status === 'idle' || (record.status === 'loading' && record.items.length === 0)) {
      state.runNodes.clear()
      setRunsStructure(container, 'loading', () => [el('p', 'empty small', '正在读取运行记录…')])
      return
    }

    if (record.status === 'unavailable') {
      state.runNodes.clear()
      setRunsStructure(container, `unavailable|${record.message}`, () => {
        const box = el('div', 'runs-empty')
        box.append(el('p', 'runs-empty-title', '读取运行记录失败'))
        box.append(el('p', 'hint', record.message || '读取 GET /api/graphs/<uuid>/runs 失败。'))
        box.append(button('重试', () => loadRuns(uuid, { reset: true })))
        return [box]
      })
      return
    }

    if (!record.items.length) {
      // 走到这里就是接口 200 + 空数组（读失败 / 404 在上面两支已经处理）：
      // 超时 / 进程级失败是钩子来不及写记录，属必然，不是记录功能坏了；其余不提。
      state.runNodes.clear()
      const run = state.detail.data && state.detail.data.run ? state.detail.data.run : normalizeRunState(null)
      setRunsStructure(container, `empty|${run.state}`, () => {
        const note = el('p', 'empty small runs-empty-note', runsEmptyText(run.state))
        if (record.status === 'loading') hint.textContent = '刷新中…'
        return [note]
      })
      return
    }

    container.dataset.mode = 'table'
    container.dataset.key = ''
    const desired = []
    if (!container.querySelector('.runs-head')) {
      const head = el('div', 'runs-head')
      head.append(
        el('span', '', '状态'),
        el('span', '', '开始时间'),
        el('span', '', '耗时'),
        el('span', '', 'run_id'),
        el('span', ''),
      )
      container.prepend(head)
    }
    desired.push(container.querySelector('.runs-head'))

    const seen = new Set()
    record.items.forEach((item, index) => {
      const key = item.runId || `row-${index}`
      seen.add(key)
      const signature = runSignature(item)
      let node = state.runNodes.get(key)
      if (!node || node.signature !== signature) {
        if (node) node.wrap.remove()
        node = buildRunRow(item, key)
        node.signature = signature
        state.runNodes.set(key, node)
      }
      desired.push(node.wrap)
    })
    for (const [key, node] of [...state.runNodes]) {
      if (seen.has(key)) continue
      node.wrap.remove()
      state.runNodes.delete(key)
      if (state.openRuns.get(uuid) === key) state.openRuns.delete(uuid)
      state.runDetails.delete(detailKey(uuid, key))
    }
    if (record.hasMore) {
      const last = [...record.items].reverse().find((item) => item.runId)
      desired.push(
        button('加载更早的记录', () => {
          if (last) loadRuns(uuid, { before: last.runId })
        }),
      )
    }

    // 顺序化：只在位置不对时 insertBefore（移动已有节点不清它的展开/滚动）
    desired.forEach((node, index) => {
      if (container.childNodes[index] !== node) {
        container.insertBefore(node, container.childNodes[index] || null)
      }
    })
    while (container.childNodes.length > desired.length) container.lastChild.remove()

    hint.textContent = record.status === 'loading' ? '刷新中…' : `共 ${record.items.length} 条`
    syncRunRows()
    restoreScroll()
  }

  /** 非表格态的整块内容：内容签名没变就不重建（避免闪烁与滚动回顶）。 */
  function setRunsStructure(container, key, build) {
    if (container.dataset.mode === 'message' && container.dataset.key === key) return
    container.dataset.mode = 'message'
    container.dataset.key = key
    container.replaceChildren(...build())
  }

  function buildRunRow(item, key) {
    const wrap = el('div', 'run')
    wrap.dataset.key = key

    const row = el('button', item.readable ? 'run-row' : 'run-row is-unreadable')
    row.type = 'button'
    row.setAttribute('aria-expanded', 'false')
    const info = runStatusInfo(item.status)
    row.append(el('span', `badge badge-tone-${info.tone}`, info.label))
    row.append(el('span', 'run-time', formatTime(item.startedText)))
    row.append(el('span', 'run-dur', formatDuration(item.duration)))
    row.append(el('span', 'run-id', item.runId || '（缺少 run_id）'))
    // 展开指示：靠 aria-expanded 驱动 CSS 旋转，不额外维护状态
    const caret = el('span', 'run-caret', '▸')
    caret.setAttribute('aria-hidden', 'true')
    row.append(caret)

    const collapse = el('div', 'collapse run-collapse')
    const inner = el('div', 'collapse-inner')
    const detail = el('div', 'run-detail')
    inner.append(detail)
    collapse.append(inner)
    collapse.inert = true
    collapse.setAttribute('aria-hidden', 'true')
    row.addEventListener('click', () => toggleRun(key))

    wrap.append(row, collapse)
    return { wrap, row, collapse, detail, item, key, signature: '' }
  }

  function toggleRun(key) {
    const uuid = state.detail.uuid
    if (!uuid) return
    if (state.openRuns.get(uuid) === key) state.openRuns.delete(uuid)
    else state.openRuns.set(uuid, key)
    syncRunRows()
  }

  function syncRunRows() {
    const uuid = state.detail.uuid
    const openKey = state.openRuns.get(uuid)
    for (const node of state.runNodes.values()) {
      const open = node.key === openKey
      node.row.setAttribute('aria-expanded', open ? 'true' : 'false')
      node.collapse.classList.toggle('is-open', open)
      node.collapse.inert = !open
      node.collapse.setAttribute('aria-hidden', open ? 'false' : 'true')
      if (!open) continue
      if (!node.item.readable) {
        node.detail.replaceChildren(
          el('p', 'note', '这条记录不可读'),
          el('p', 'note muted', `（${node.item.reason || '字段缺失'}；不发请求）`),
        )
        continue
      }
      ensureRunDetail(uuid, node.item.runId)
      renderRunDetailFor(uuid, node.item.runId)
    }
  }

  const detailKey = (uuid, runId) => `${uuid}|${runId}`

  function ensureRunDetail(uuid, runId) {
    const key = detailKey(uuid, runId)
    if (state.runDetails.has(key)) return
    state.runDetails.set(key, { status: 'loading' })
    fetchRunDetail(uuid, runId)
  }

  async function fetchRunDetail(uuid, runId) {
    const key = detailKey(uuid, runId)
    if (mock.runs) {
      const found = MOCK_RUNS.find((run) => run.run_id === runId)
      state.runDetails.set(
        key,
        found ? { status: 'ready', run: normalizeRunRecord(found) } : { status: 'missing', message: '没有这条运行记录' },
      )
      renderRunDetailFor(uuid, runId)
      return
    }

    const result = await request(`/api/graphs/${uuid}/runs/${encodeURIComponent(runId)}`)
    if (!result.ok) {
      state.runDetails.set(
        key,
        result.status === 404 ? { status: 'missing', message: explainFailure(result) } : { status: 'error', message: explainFailure(result) },
      )
    } else {
      const body = result.payload
      if (body && typeof body === 'object' && !Array.isArray(body) && body.ok === false) {
        state.runDetails.set(key, { status: 'missing', message: String(body.error || '没有这条运行记录') })
      } else {
        // 成功体是裸记录对象；顺带容忍 {run:{...}} 信封
        const raw =
          body && typeof body === 'object' && !Array.isArray(body) && body.run && typeof body.run === 'object'
            ? body.run
            : body
        if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
          state.runDetails.set(key, { status: 'error', message: '接口返回的不是运行记录对象' })
        } else {
          state.runDetails.set(key, { status: 'ready', run: normalizeRunRecord(raw) })
        }
      }
    }
    renderRunDetailFor(uuid, runId)
  }

  function renderRunDetailFor(uuid, runId) {
    if (state.detail.uuid !== uuid) return
    const node = state.runNodes.get(runId)
    if (!node) return
    const record = state.runDetails.get(detailKey(uuid, runId)) || { status: 'loading' }
    node.detail.replaceChildren(buildRunDetailBody(uuid, runId, record))
    restoreScroll()
  }

  function buildRunDetailBody(uuid, runId, record) {
    const fragment = document.createDocumentFragment()
    if (record.status === 'ready') {
      fragment.append(buildRunRecord(uuid, runId, record.run))
      return fragment
    }
    if (record.status === 'missing') {
      fragment.append(el('p', 'note', record.message || '没有这条运行记录'))
      return fragment
    }
    if (record.status === 'error') {
      fragment.append(el('p', 'note', `读取这条记录失败：${record.message}`))
      fragment.append(
        button('重试', () => {
          state.runDetails.delete(detailKey(uuid, runId))
          ensureRunDetail(uuid, runId)
        }),
      )
      return fragment
    }
    fragment.append(el('p', 'note muted', '正在读取记录…'))
    return fragment
  }

  /**
   * 摘要里的一格：<div class="fact"><dt>标签</dt><dd>值</dd></div>。
   * wide=true 时占满整行（run_id 用）。value 可以直接给 DOM 节点（例如状态徽标）。
   */
  function runFact(label, value, valueTag = '', wide = false) {
    const cell = el('div', wide ? 'fact is-wide' : 'fact')
    cell.append(el('dt', '', label))
    const dd = el('dd')
    if (value && typeof value === 'object' && typeof value.nodeType === 'number') {
      dd.append(value)
    } else if (valueTag) {
      dd.append(el(valueTag, '', String(value)))
    } else {
      dd.append(document.createTextNode(String(value)))
    }
    cell.append(dd)
    return cell
  }

  /** 一条运行记录的摘要：小网格（每格「小标签 + 值」），run_id 单独一行。 */
  function buildRunRecord(uuid, runId, run) {
    const fragment = document.createDocumentFragment()

    const facts = el('dl', 'run-facts')
    const info = runStatusInfo(run.status)
    facts.append(runFact('状态', el('span', `badge badge-tone-${info.tone}`, info.label)))
    facts.append(runFact('开始', formatTime(run.startedText)))
    facts.append(runFact('耗时', formatDuration(run.duration)))
    if (run.label) facts.append(runFact('标签', run.label, 'code'))
    if (run.source) facts.append(runFact('来源', run.source, 'code'))
    // run_id 单独占一行，等宽小字，不和其他信息挤一格
    facts.append(runFact('run_id', run.runId || '—', 'code', true))
    fragment.append(facts)

    if (run.newer) {
      fragment.append(el('p', 'note', `这条记录来自更新的版本（v${run.version}），只显示认得的字段。`))
    }
    if (run.truncated) fragment.append(el('p', 'note muted', '记录被截断：超长预览或整条记录被压缩过。'))
    if (run.error) fragment.append(el('p', 'note is-fail', `本轮错误：${run.error}`))

    fragment.append(el('h4', '', '输入 env'))
    fragment.append(buildEnvBlock(run.env))

    fragment.append(el('h4', '', '最终输出（末端节点）'))
    fragment.append(buildOutputBlock(uuid, runId, run.output))

    fragment.append(el('h4', '', '节点错误'))
    fragment.append(buildErrorBlock(run.errors))
    return fragment
  }

  function buildEnvBlock(env) {
    const entries = Object.entries(env)
    if (!entries.length) return el('p', 'note muted', '—（这条记录没有环境变量）')
    const list = el('dl', 'kv')
    for (const [name, value] of entries) {
      list.append(el('dt', '', name))
      const redacted = value === '<redacted>'
      const item = el('dd')
      // 脱敏在服务端做：<redacted> 原样显示，不二次处理、不尝试还原
      item.textContent = redacted ? '<redacted>' : previewText(value)
      if (redacted) item.className = 'is-redacted'
      list.append(item)
    }
    return list
  }

  function buildOutputBlock(uuid, runId, output) {
    const entries = Object.entries(output)
    if (!entries.length) return el('p', 'note muted', '—（这次运行没有末端节点输出）')
    const wrap = el('div', 'outputs')
    for (const [nodeId, ports] of entries) {
      const nodeBox = el('div', 'out-node')
      const head = el('div', 'out-node-head')
      head.append(el('code', '', nodeId))
      head.append(el('span', 'badge badge-tone-neutral', '末端节点'))
      nodeBox.append(head)
      const portEntries =
        ports && typeof ports === 'object' && !Array.isArray(ports) ? Object.entries(ports) : []
      if (!portEntries.length) nodeBox.append(el('p', 'note muted', '—（该节点没有输出端口）'))
      for (const [port, value] of portEntries) {
        const portBox = el('div', 'out-port')
        portBox.append(el('code', '', port))
        const text = previewText(value)
        const pre = el('pre', 'port-preview')
        pre.textContent = text
        if (needsClamp(text)) {
          const textKey = `${uuid}|${runId}|${nodeId}|${port}`
          const toggle = el('button', 'btn link', state.expandedText.has(textKey) ? '收起' : '展开全文')
          toggle.type = 'button'
          if (state.expandedText.has(textKey)) pre.classList.add('is-open')
          toggle.addEventListener('click', () => {
            const open = !state.expandedText.has(textKey)
            if (open) state.expandedText.add(textKey)
            else state.expandedText.delete(textKey)
            pre.classList.toggle('is-open', open)
            toggle.textContent = open ? '收起' : '展开全文'
          })
          portBox.append(pre, toggle)
        } else {
          portBox.append(pre)
        }
        nodeBox.append(portBox)
      }
      wrap.append(nodeBox)
    }
    return wrap
  }

  function buildErrorBlock(errors) {
    const entries = Object.entries(errors)
    if (!entries.length) return el('p', 'note muted', '—')
    const list = el('ul', 'error-list')
    for (const [nodeId, reason] of entries) {
      const item = el('li')
      item.append(el('code', '', `${nodeId}：`), document.createTextNode(previewText(reason)))
      list.append(item)
    }
    return list
  }

  // -- 日志 / 执行结果区（沿用现有面板那一套） ----------------------------
  function renderResult(data) {
    const uuid = state.detail.uuid
    const entry = state.lastRun && state.lastRun.uuid === uuid ? state.lastRun : null
    const live = entry && entry.result ? entry.result : null
    // 本次执行在 POST 阶段就黄了（超时被中止 / 图不存在 / 后端拒绝）：没有结构化结果
    const failure = !live && entry && entry.failure ? entry.failure : null
    const last = (data && data.last_result) || null
    const run = (data && data.run) || normalizeRunState(null)
    const box = $('detail-result')
    const idle = $('detail-result-idle')

    // 轮询每 2 秒都会走一遍这里：内容没变就别重建 DOM（会打断 <details> 与滚动）
    const key = live
      ? `live:${entry.seq}`
      : failure
        ? `failure:${entry.seq}`
        : last
          ? `last:${last.run_id || ''}:${String(last.ok)}:${String(last.truncated)}:${run.state}`
          : 'none'
    if (state.resultKey === key) return
    state.resultKey = key

    if (!live && !failure && !last) {
      box.hidden = true
      idle.hidden = false
      return
    }
    box.hidden = false
    idle.hidden = true

    const errorsBox = $('detail-result-errors')
    const nodesBox = $('detail-result-nodes')
    const line = $('detail-result-line')
    const truncated = $('detail-result-truncated')
    errorsBox.replaceChildren()
    nodesBox.replaceChildren()
    line.classList.remove('is-timeout')

    if (failure) {
      // 不给节点结果，也不回落到上一次成功：这句只描述本次
      line.textContent = failure.text
      line.classList.toggle('is-timeout', failure.tone === 'timeout')
      truncated.hidden = true
      $('detail-result-raw-title').textContent = '本次执行结果 JSON'
      setRawJson({ ok: false, error: failure.text })
      return
    }

    if (live) {
      const flow = live.flow || {}
      line.textContent =
        `本次执行${live.ok ? '成功' : '失败'} · 用时 ${formatDuration(flow.duration_ms)}` +
        ` · run_id ${flow.run_id ?? '—'} · 引擎 ${flow.engine ?? '—'}`
      truncated.hidden = !live.truncated
      $('detail-result-raw-title').textContent = '本次执行结果 JSON'
      for (const message of live.errors || []) {
        errorsBox.append(el('li', '', summarize(message, 300)))
      }
      for (const node of orderNodes(live.nodes, live.order)) {
        nodesBox.append(renderNode(node))
      }
      if (!nodesBox.children.length) {
        nodesBox.append(el('li', 'node-none', '这次执行没有返回节点结果。'))
      }
      setRawJson(live)
      return
    }

    // 超时那轮平台连摘要都没落（last_result 是 ok:false + 两个 null）：
    // 只说超时，不写「失败」，也不拿 — 去填 run_id / 用时
    if (run.state === 'timeout') {
      line.textContent = '最近一次：执行超时，未产出结果'
      line.classList.add('is-timeout')
      truncated.hidden = true
      $('detail-result-raw-title').textContent = '最近执行摘要 JSON'
      setRawJson(last)
      return
    }

    // 只把有值的字段拼进那一行：null 不显示成「用时 — · run_id —」
    const parts = [`最近一次：${last.ok ? '成功' : '失败'}`]
    const seconds = numberOrNull(last.duration_ms)
    if (seconds !== null) parts.push(`用时 ${formatDuration(seconds)}`)
    if (typeof last.run_id === 'string' && last.run_id) parts.push(`run_id ${last.run_id}`)
    const detailHint = parts.length > 1 ? '（平台只保存摘要；完整节点结果要在本页执行一次）' : ''
    line.textContent = `${parts.join(' · ')}${detailHint}`
    truncated.hidden = true
    $('detail-result-raw-title').textContent = '最近执行摘要 JSON'
    setRawJson(last)
  }

  function renderNode(node) {
    const item = el('li', node.error ? 'node is-failed' : 'node')
    const head = el('div', 'node-head')
    head.append(el('span', 'node-id', node.id || '?'))
    head.append(el('span', 'node-comp', node.component || ''))
    head.append(el('span', 'node-ms', formatDuration(node.ms)))
    item.append(head)

    const outputs = node.outputs && typeof node.outputs === 'object' ? Object.entries(node.outputs) : []
    if (outputs.length) {
      const list = el('ul', 'outs')
      for (const [port, value] of outputs) {
        const row = el('li')
        row.append(el('code', '', port))
        row.append(el('span', '', outputSummary(value)))
        list.append(row)
      }
      item.append(list)
      // 平台兜底截断时只清空 outputs 并打 truncated，节点本身还在
      if (node.truncated) item.append(el('p', 'node-none', '该节点输出过大，已被平台截断。'))
    } else if (!node.error) {
      item.append(el('p', 'node-none', '（无输出）'))
    }
    if (node.error) item.append(el('p', 'node-error', summarize(node.error, 400)))
    return item
  }

  function setRawJson(payload) {
    let text
    try {
      text = JSON.stringify(payload, null, 2)
    } catch {
      text = '（结果无法序列化）'
    }
    $('detail-result-json').textContent =
      text.length > RAW_JSON_LIMIT ? `${text.slice(0, RAW_JSON_LIMIT)}\n…（JSON 过长，已截断显示）` : text
  }

  // -- 操作 --------------------------------------------------------------
  // 中止后的定案节奏：立即读一次详情，仍未定案再等 400ms，共 3 次（总等待 ≤ 800ms）。
  // 只读 run.timeout_s 这类机器可读字段，绝不解析 error 文案。
  const ABORT_PROBE_DELAYS = [0, 400, 400]
  const ABORT_PENDING_TEXT = '执行被中止，正在确认原因…'

  /** 读一张图的运行态（已归一）；读不到 / 形状不对返回 null。mock-run 与 refreshDetail 同口径。 */
  async function probeRunState(uuid) {
    if (mock.run) return normalizeRunState(mockRunPayload())
    try {
      const body = await api(`/api/graphs/${uuid}`)
      if (!body || typeof body !== 'object' || Array.isArray(body)) return null
      return normalizeRunState(body.run)
    } catch {
      return null
    }
  }

  /**
   * POST /run 被 409 + code=run_timeout 拒了之后定案「到底是不是超时」：
   * 1) 先给中性 notice（绝不停在这句上）；
   * 2) 立即读详情；run.state 已定案就收工，否则等 400ms 再读，共 3 次；
   * 3) timeout -> 警示色「执行超时，已中止（上限 N 秒）」；failed / idle / ended -> 红「执行失败：…」；
   *    3 次都定不下来（仍 running 或读不到详情）-> 警示色且不带秒数。
   * 返回定案结果：'timeout' | 'failed' | 'unknown'，供结果区写「本次执行…」。
   */
  async function resolveAbortNotice(uuid, message) {
    notify('info', ABORT_PENDING_TEXT)
    for (const delay of ABORT_PROBE_DELAYS) {
      if (delay > 0) await new Promise((resolve) => window.setTimeout(resolve, delay))
      const run = await probeRunState(uuid)
      if (!run) continue
      if (run.state === 'timeout') {
        notify('warn', timeoutNoticeText(run))
        return 'timeout'
      }
      if (run.state === 'failed' || run.state === 'idle' || run.state === 'ended') {
        notify('error', `执行失败：${message}`)
        return 'failed'
      }
      // 仍是 running（或认不出的 state）：还没定案，继续等下一轮
    }
    notify('warn', timeoutNoticeText(null))
    return 'unknown'
  }

  /**
   * 执行：在二级页就地跑——状态条与结果区自己变，不弹整页提示（notice 仍留一条）。
   * 列表页没有执行按钮，所以这里只处理详情页当前这张图。
   */
  async function runGraph(uuid) {
    if (state.running.has(uuid)) return
    state.running.add(uuid)
    render()
    notify('info', `正在执行：${uuid}`)
    schedule()
    const markFailure = (text, tone) => {
      // 本次执行没结果：绝不能留着上一次的成功冒充「本次」
      state.lastRunSeq += 1
      state.lastRun = { uuid, failure: { text, tone }, seq: state.lastRunSeq }
    }
    try {
      const result = await api(`/api/graphs/${uuid}/run`, { method: 'POST', timeout: 0 })
      state.lastRunSeq += 1
      state.lastRun = { uuid, result, seq: state.lastRunSeq }
      if (result.ok) {
        notify('success', `执行完成：${uuid}`)
      } else {
        notify('error', `执行失败：${summarize((result.errors || [])[0] || '未知错误', 200)}`)
      }
    } catch (err) {
      // 超时只认机器可读分类码：409 + code=run_timeout 才进中性→定案流程。
      // 409 是 ManagerError 一整族（未就绪 / 初始化中 / 初始化超时 / 图错误态 / 执行超时），
      // 没有 code 的 409 与其它非 2xx 一样立即报失败：不探测、不等待。
      const message = err && err.message ? err.message : '未知错误'
      if (err && err.status === 404) {
        const text = notFoundText(message)
        notify('error', text)
        markFailure(text, 'error')
      } else if (err && err.status === 409 && err.code === 'run_timeout') {
        const verdict = await resolveAbortNotice(uuid, message)
        if (verdict === 'failed') markFailure(`本次执行失败：${message}`, 'error')
        else markFailure('本次执行超时，已中止', 'timeout')
      } else {
        notify('error', `执行失败：${message}`)
        markFailure(`本次执行失败：${message}`, 'error')
      }
    } finally {
      state.running.delete(uuid)
      render()
      // 第三种拉运行记录的时机：该图执行结束
      if (state.route.view === 'detail' && state.detail.uuid === uuid) loadRuns(uuid, { reset: true })
      refresh()
    }
  }

  async function reinitGraph(uuid) {
    notify('info', `正在重新初始化：${uuid}`)
    try {
      const meta = await api(`/api/graphs/${uuid}/init`, { method: 'POST', timeout: 0 })
      if (meta.status === 'ready') {
        notify('success', `已重新初始化：${uuid}`)
      } else {
        notify('error', `重新初始化失败：${summarize(meta.error || meta.status, 200)}`)
      }
    } catch (err) {
      notify('error', `重新初始化失败：${err.message}`)
    } finally {
      await refresh()
    }
  }

  async function removeGraph(uuid) {
    const graph = state.graphs.find((item) => item.uuid === uuid) || { uuid, name: uuid }
    if (state.running.has(uuid)) {
      notify('error', `正在执行，不能删除：${graph.name || uuid}`)
      return
    }
    const label = graph.name || uuid
    if (
      !window.confirm(
        `删除图「${label}」？\nUUID：${uuid}\n\n常驻进程和图目录会一起删除，不能恢复。`,
      )
    ) {
      return
    }
    try {
      await api(`/api/graphs/${uuid}`, { method: 'DELETE' })
      state.detailListRefreshed.add(uuid)
      notify('success', `已删除「${label}」`)
      // 删除成功 -> 清 hash 回列表（不许停在刚被删的图上）
      if (state.route.view === 'detail' && state.route.uuid === uuid) {
        backToList()
        return
      }
      await refresh()
    } catch (err) {
      notify('error', `删除失败：${err.message}`)
    }
  }

  async function submitFile(event) {
    const input = event.target
    const file = input.files && input.files[0]
    input.value = '' // 同一个文件要能再选一次
    if (!file) return
    notify('info', `正在提交「${file.name}」…`)
    try {
      const payload = await api('/api/graphs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/zip' },
        body: file,
      })
      notify('success', `已受理「${file.name}」：${payload.uuid}（${statusInfo(payload.status).label}）`)
      await refresh()
    } catch (err) {
      notify('error', `提交失败：${err.message}`)
    }
  }

  /** 当前视图渲染一次（两个视图互斥；渲染函数自己判断状态）。 */
  function render() {
    if (state.route.view === 'detail') renderDetail()
    else renderList()
  }

  // -- 绑定 --------------------------------------------------------------
  $('refresh').addEventListener('click', () => refresh())
  $('submit').addEventListener('click', () => $('zip').click())
  $('zip').addEventListener('change', submitFile)
  $('detail-copy').addEventListener('click', () => {
    const uuid = state.route.view === 'detail' ? state.route.uuid : ''
    copyUuid(uuid)
  })
  $('detail-back').addEventListener('click', () => backToList())
  $('detail-gone-back').addEventListener('click', () => backToList())
  $('detail-failed-back').addEventListener('click', () => backToList())
  $('detail-retry').addEventListener('click', () => {
    if (state.route.view !== 'detail') return
    const uuid = state.route.uuid
    state.detail = { uuid, status: 'loading', message: '', data: null }
    renderDetail()
    // 上一次没读到的图定义/运行记录也一起重试（只重试失败的，不无谓重拉已就绪的）
    loadFlow(uuid)
    loadRuns(uuid, { reset: true })
    refresh()
    schedule()
  })
  $('detail-run-btn').addEventListener('click', () => {
    if (state.route.view === 'detail') runGraph(state.route.uuid)
  })
  $('detail-reinit-btn').addEventListener('click', () => {
    if (state.route.view === 'detail') reinitGraph(state.route.uuid)
  })
  $('detail-remove-btn').addEventListener('click', () => {
    if (state.route.view === 'detail') removeGraph(state.route.uuid)
  })
  $('detail-refresh-runs').addEventListener('click', () => {
    const uuid = state.detail.uuid
    if (!uuid) return
    loadFlow(uuid)
    loadRuns(uuid, { reset: true })
  })
  $('detail-preview').addEventListener('scroll', saveScroll, { passive: true })
  window.addEventListener('scroll', saveScroll, { passive: true })
  window.addEventListener('hashchange', () => {
    applyRoute()
    refresh()
    schedule()
  })
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh()
  })

  $('curl-example').textContent =
    `curl -X POST --data-binary @graph.zip -H "Content-Type: application/zip" ` +
    `${window.location.origin}/api/graphs`

  renderMockBanner()
  if (mock.runs || mock.flow || mock.run) {
    console.info('[wfplatform] MOCK 模式：', {
      'mock-runs': mock.runs,
      'mock-flow': mock.flow,
      'mock-run': mock.run || false,
    })
  }
  // 1 秒一跳：running 的数字在两次轮询之间也要动，不能卡住
  window.setInterval(tickRuns, 1000)

  applyRoute() // 首次进站就按 hash 落到一级或二级（非法 hash 在这里被清掉）
  refresh()
  schedule()
}

if (typeof window !== 'undefined' && typeof document !== 'undefined') boot()
