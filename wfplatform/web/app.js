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

/** 下一轮轮询间隔：有初始化中/待初始化的图、或本地有执行在跑，就走 2 秒。 */
function pollDelay(graphs, runningCount = 0) {
  if (runningCount > 0) return POLL_FAST_MS
  const active =
    Array.isArray(graphs) &&
    graphs.some((item) => item.status === 'pending' || item.status === 'initializing')
  return active ? POLL_FAST_MS : POLL_IDLE_MS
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

// ---- 页面 ---------------------------------------------------------------

function boot() {
  const $ = (id) => document.getElementById(id)
  const SVG_NS = 'http://www.w3.org/2000/svg'

  const mock = {
    runs: flagOn('mock-runs'),
    flow: flagOn('mock-flow'),
  }

  const state = {
    graphs: [], // GET /api/graphs 的原始条目（只有 uuid/name/created_at/status）
    details: new Map(), // uuid -> GET /api/graphs/{uuid}，用来补 error 与 last_result
    views: new Map(), // uuid -> 卡片视图（DOM 引用 + 渲染缓存），刷新时就地更新不重建
    running: new Set(), // 本页面正在执行的 uuid
    timer: 0,
    refreshing: false,
    // 详情就地展开：同时只开一张
    detailUuid: '',
    flows: new Map(), // uuid -> { status, flow, message }（展开时才拉一次）
    runs: new Map(), // uuid -> { status, items, message, hasMore }
    openRuns: new Map(), // uuid -> 展开着的那条运行记录的 key
    runDetails: new Map(), // `${uuid}|${runId}` -> { status, run, message }
    scroll: new Map(), // uuid -> { panel, preview, runs } 的滚动位置
    expandedText: new Set(), // 展开了全文的端口预览 key
    lastRun: null, // { uuid, result, seq }：本次页面里最近一次执行结果（平台只存摘要）
    lastRunSeq: 0,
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

  function renderMockBanner() {
    const parts = []
    if (mock.runs) parts.push('运行记录')
    if (mock.flow) parts.push('图定义')
    const box = $('mock-banner')
    box.hidden = parts.length === 0
    box.textContent = parts.length
      ? `MOCK 数据：${parts.join(' / ')}来自页面内置假数据，不是真实运行结果。开关：?mock-runs=1 / ?mock-flow=1`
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
      throw new Error(result.error || reason)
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

  /** 非安全上下文（例如用局域网 IP 打开）没有 clipboard API，退回 textarea。 */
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

  async function copyUuid(uuid) {
    const copied = await copyText(uuid)
    notify(copied ? 'success' : 'error', copied ? 'UUID 已复制' : '复制失败，请手动选中 UUID')
  }

  // -- 取数 --------------------------------------------------------------
  function schedule() {
    window.clearTimeout(state.timer)
    // 页面在后台时不发请求，也不必每 2 秒醒一次
    const delay = document.hidden ? POLL_IDLE_MS : pollDelay(state.graphs, state.running.size)
    state.timer = window.setTimeout(async () => {
      if (document.hidden) {
        schedule()
        return
      }
      await refresh()
    }, delay)
  }

  async function refresh() {
    if (state.refreshing) return
    state.refreshing = true
    $('refresh').disabled = true
    try {
      const list = await api('/api/graphs')
      state.graphs = Array.isArray(list) ? list : []
      await loadDetails()
      $('loading').hidden = true
      render()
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
   * 列表接口不含 error 与 last_result，逐张补详情；暂时取不到就留上一份，别让卡片闪空。
   * 注意：详情接口不带图定义（图定义走 /flow，只在展开时拉一次）。
   */
  async function loadDetails() {
    const next = new Map()
    await Promise.all(
      state.graphs.map(async (graph) => {
        try {
          next.set(graph.uuid, await api(`/api/graphs/${graph.uuid}`))
        } catch {
          const previous = state.details.get(graph.uuid)
          if (previous) next.set(graph.uuid, previous)
        }
      }),
    )
    state.details = next
  }

  // -- 渲染 --------------------------------------------------------------
  function render() {
    renderStats()
    const list = $('graphs')
    const alive = new Set()
    let index = 0
    for (const graph of state.graphs) {
      if (!graph || typeof graph.uuid !== 'string') continue
      alive.add(graph.uuid)
      const view = state.views.get(graph.uuid) || createCard(graph.uuid)
      updateCard(view, graph)
      // 只在位置不对时才移动节点：重新 append 同一节点会把它摘下再插入，
      // 子元素（面板/预览）的滚动位置会被清零，看着像闪一下。
      if (list.children[index] !== view.el) list.insertBefore(view.el, list.children[index] || null)
      index += 1
    }
    for (const [uuid, view] of state.views) {
      if (alive.has(uuid)) continue
      view.el.remove()
      state.views.delete(uuid)
      forgetGraph(uuid)
    }
    while (list.children.length > index) list.children[index].remove()
    if (state.detailUuid && !alive.has(state.detailUuid)) state.detailUuid = ''
    const empty = state.graphs.length === 0
    list.hidden = empty
    $('empty').hidden = !empty
  }

  function renderStats() {
    const total = state.graphs.length
    const ready = state.graphs.filter((graph) => graph.status === 'ready').length
    const errors = state.graphs.filter((graph) => graph.status === 'error').length
    const busy = state.graphs.filter(
      (graph) => graph.status === 'pending' || graph.status === 'initializing',
    ).length
    const parts = [`共 ${total} 张`, `就绪 ${ready}`, `错误 ${errors}`]
    if (busy) parts.push(`初始化中 ${busy}`)
    if (state.running.size) parts.push(`执行中 ${state.running.size}`)
    $('stats').textContent = parts.join(' · ')
  }

  /** 卡片 DOM 只建一次；之后刷新只改文字与状态，不动子结构。 */
  function createCard(uuid) {
    const template = $('card-template')
    const el0 = template.content.firstElementChild.cloneNode(true)
    const q = (selector) => el0.querySelector(selector)
    const view = {
      uuid,
      el: el0,
      // 卡片
      name: q('.graph-name'),
      badge: q('.card-badge'),
      uuidCode: q('.card-uuid'),
      copyBtn: q('.card-copy'),
      created: q('.meta-created'),
      duration: q('.meta-duration'),
      error: q('.card-error'),
      runBtn: q('.card-run'),
      reinitBtn: q('.card-reinit'),
      detailBtn: q('.card-detail'),
      removeBtn: q('.card-remove'),
      // 就地展开的面板
      collapse: q('.card-panel-collapse'),
      panel: q('.panel'),
      panelBadge: q('.panel-badge'),
      panelUuid: q('.panel-uuid'),
      panelCopy: q('.panel-copy'),
      panelCreated: q('.panel-created'),
      panelError: q('.panel-error'),
      panelRunBtn: q('.panel-run'),
      panelRefreshBtn: q('.panel-refresh'),
      preview: q('.preview'),
      previewHint: q('.preview-hint'),
      runs: q('.runs'),
      runsHint: q('.runs-hint'),
      result: q('.result'),
      resultTruncated: q('.result-truncated'),
      resultLine: q('.result-line'),
      resultErrors: q('.result-errors'),
      resultNodes: q('.result-nodes'),
      resultRawTitle: q('.result-raw-title'),
      resultJson: q('.result-json'),
      resultIdle: q('.result-idle'),
      // 每次 renderPanelRuns 重建的运行记录行
      runNodes: new Map(),
      // 本页执行结果的渲染签名（内容没变就不重建）
      resultKey: '',
    }

    const panelId = `panel-${uuid}`
    view.panel.id = panelId
    view.detailBtn.setAttribute('aria-controls', panelId)
    view.collapse.inert = true
    view.collapse.setAttribute('aria-hidden', 'true')

    view.copyBtn.addEventListener('click', () => copyUuid(uuid))
    view.panelCopy.addEventListener('click', () => copyUuid(uuid))
    view.runBtn.addEventListener('click', () => runGraph(uuid))
    view.panelRunBtn.addEventListener('click', () => runGraph(uuid))
    view.reinitBtn.addEventListener('click', () => reinitGraph(uuid))
    view.removeBtn.addEventListener('click', () => removeGraph(uuid))
    view.detailBtn.addEventListener('click', () => {
      setExpanded(state.detailUuid === uuid ? '' : uuid)
    })
    view.panelRefreshBtn.addEventListener('click', () => {
      loadFlow(uuid)
      loadRuns(uuid, { reset: true })
    })
    view.panel.addEventListener('scroll', () => saveScroll(view), { passive: true })
    view.preview.addEventListener('scroll', () => saveScroll(view), { passive: true })

    state.views.set(uuid, view)
    syncExpanded(view)
    return view
  }

  function updateCard(view, graph) {
    const detail = state.details.get(graph.uuid) || {}
    const running = state.running.has(graph.uuid)
    const info = running ? { label: '执行中', tone: 'busy' } : statusInfo(graph.status)

    view.name.textContent = graph.name || '(未命名)'
    view.badge.className = `badge card-badge badge-tone-${info.tone}`
    view.badge.textContent = info.label
    view.uuidCode.textContent = graph.uuid
    view.created.textContent = `创建 ${formatTime(graph.created_at)}`
    const last = detail.last_result
    view.duration.textContent = last ? formatDuration(last.duration_ms) : '—'

    const error = typeof detail.error === 'string' ? detail.error : ''
    view.error.hidden = !error
    view.error.textContent = summarize(error)
    view.el.classList.toggle('is-error', graph.status === 'error')

    view.runBtn.disabled = running
    view.removeBtn.disabled = running
    view.reinitBtn.hidden = !(graph.status === 'error' && !running)

    // 面板里的同一份信息
    view.panelBadge.className = `badge panel-badge badge-tone-${info.tone}`
    view.panelBadge.textContent = info.label
    view.panelUuid.textContent = graph.uuid
    view.panelCreated.textContent = `创建 ${formatTime(graph.created_at || detail.created_at)}`
    view.panelError.hidden = !error
    view.panelError.textContent = error
    view.panelRunBtn.disabled = running

    renderPanelResult(view, detail)
    syncExpanded(view)
  }

  /** 同时只展开一张：把展开状态同步到所有卡片（不动 DOM 结构，靠 CSS 过渡）。 */
  function syncExpanded(view) {
    const open = state.detailUuid === view.uuid
    view.collapse.classList.toggle('is-open', open)
    view.el.classList.toggle('is-open', open)
    view.detailBtn.setAttribute('aria-expanded', open ? 'true' : 'false')
    view.detailBtn.textContent = open ? '收起' : '详情'
    view.detailBtn.classList.toggle('is-active', open)
    view.collapse.inert = !open
    view.collapse.setAttribute('aria-hidden', open ? 'false' : 'true')
  }

  function setExpanded(uuid) {
    state.detailUuid = uuid || ''
    for (const view of state.views.values()) syncExpanded(view)
    if (uuid) {
      const view = state.views.get(uuid)
      // 运行记录只在三种时机拉：展开详情、手动刷新、该图执行结束
      loadFlow(uuid)
      loadRuns(uuid, { reset: true })
      if (view) restoreScroll(view)
    }
  }

  function saveScroll(view) {
    const record = state.scroll.get(view.uuid) || {}
    record.panel = view.panel.scrollTop
    record.preview = view.preview.scrollTop
    record.runs = view.runs.scrollTop
    state.scroll.set(view.uuid, record)
  }

  /** 重建面板内容后把滚动位置放回去（重建会把它清零）。 */
  function restoreScroll(view) {
    const record = state.scroll.get(view.uuid)
    if (!record) return
    window.requestAnimationFrame(() => {
      if (typeof record.panel === 'number') view.panel.scrollTop = record.panel
      if (typeof record.preview === 'number') view.preview.scrollTop = record.preview
      if (typeof record.runs === 'number') view.runs.scrollTop = record.runs
    })
  }

  function forgetGraph(uuid) {
    state.flows.delete(uuid)
    state.runs.delete(uuid)
    state.openRuns.delete(uuid)
    state.scroll.delete(uuid)
    for (const key of [...state.runDetails.keys()]) {
      if (key.startsWith(`${uuid}|`)) state.runDetails.delete(key)
    }
    if (state.lastRun && state.lastRun.uuid === uuid) state.lastRun = null
  }

  // -- 图预览（只读，从不回写图定义） ------------------------------------
  // 只在展开详情、或手动刷新时拉一次；不随 2 秒轮询重复拉。
  async function loadFlow(uuid) {
    const record = state.flows.get(uuid) || {}
    if (record.status === 'loading') return
    state.flows.set(uuid, { status: 'loading', flow: record.flow || null, message: '' })
    renderPanelFlow(uuid)

    if (mock.flow) {
      state.flows.set(uuid, { status: 'ready', flow: MOCK_FLOW, message: '' })
      renderPanelFlow(uuid)
      return
    }

    const result = await request(`/api/graphs/${uuid}/flow`)
    if (!result.ok) {
      // 404 / 失败 -> 「暂无图定义」空态，灰字，不报红
      state.flows.set(uuid, { status: 'empty', flow: null, message: explainFailure(result) })
    } else {
      const body = result.payload
      const flow = body && typeof body === 'object' && !Array.isArray(body) ? body : null
      state.flows.set(
        uuid,
        flow
          ? { status: 'ready', flow, message: '' }
          : { status: 'empty', flow: null, message: '接口返回的不是图定义对象' },
      )
    }
    renderPanelFlow(uuid)
  }

  function renderPanelFlow(uuid) {
    const view = state.views.get(uuid)
    if (!view) return
    const record = state.flows.get(uuid) || { status: 'idle', flow: null, message: '' }
    view.preview.replaceChildren()
    view.previewHint.hidden = true
    view.previewHint.textContent = ''

    if (!record.flow) {
      view.preview.append(
        el('p', 'empty small', record.status === 'loading' ? '正在读取图定义…' : '暂无图定义，无法画预览'),
      )
      if (record.message) {
        view.previewHint.hidden = false
        view.previewHint.textContent = `（${record.message}）`
      }
      return
    }

    const graph = flowToGraph(record.flow)
    if (!graph.nodes.length) {
      view.preview.append(el('p', 'empty small', '图定义里没有节点，无法画预览。'))
      return
    }
    view.preview.append(buildFlowSvg(graph, `flow-arrow-${uuid}`))
    const notes = [`${graph.nodes.length} 个节点 · ${graph.terminals} 个末端节点 · 只读预览`]
    if (graph.skipped) notes.push(`已忽略 ${graph.skipped} 条无法识别的连线（自环或来源不存在）`)
    view.previewHint.hidden = false
    view.previewHint.textContent = notes.join(' · ')
    restoreScroll(view)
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
    const record = state.runs.get(uuid) || { status: 'idle', items: [], message: '', hasMore: false }
    if (record.status === 'loading') return
    state.runs.set(uuid, { ...record, status: 'loading', message: '' })
    renderPanelRuns(uuid)

    let page
    if (mock.runs) {
      page = mockRunsPage(before)
    } else {
      page = await fetchRunsPage(uuid, before)
    }

    if (!page.ok) {
      // 404 / ok:false / 请求失败：统一空态，不弹红 notice、不整页报错
      state.runs.set(uuid, {
        status: 'unavailable',
        items: reset ? [] : record.items,
        message: page.message,
        hasMore: false,
      })
    } else {
      const items = !before ? page.items : record.items.concat(page.items)
      state.runs.set(uuid, {
        status: 'ready',
        items,
        message: '',
        hasMore: page.items.length >= RUNS_PAGE,
      })
    }
    renderPanelRuns(uuid)
  }

  async function fetchRunsPage(uuid, before) {
    const query = before
      ? `?limit=${RUNS_PAGE}&before=${encodeURIComponent(before)}`
      : `?limit=${RUNS_PAGE}`
    const result = await request(`/api/graphs/${uuid}/runs${query}`)
    if (!result.ok) return { ok: false, message: explainFailure(result) }
    const body = result.payload
    if (body && typeof body === 'object' && !Array.isArray(body) && body.ok === false) {
      return { ok: false, message: String(body.error || '接口返回 ok:false') }
    }
    // 成功体是裸数组；顺带容忍 {runs:[...]} 信封，避免接口先按老形状上线
    const list = Array.isArray(body) ? body : body && Array.isArray(body.runs) ? body.runs : null
    if (!list) return { ok: false, message: '接口返回的不是运行记录数组' }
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

  function renderPanelRuns(uuid) {
    const view = state.views.get(uuid)
    if (!view) return
    const record = state.runs.get(uuid) || { status: 'idle', items: [], message: '', hasMore: false }
    view.runNodes.clear()
    view.runs.replaceChildren()
    view.runsHint.textContent = ''

    if (record.status === 'idle' || (record.status === 'loading' && record.items.length === 0)) {
      view.runs.append(el('p', 'empty small', '正在读取运行记录…'))
      return
    }

    if (record.status === 'unavailable') {
      const box = el('div', 'runs-empty')
      box.append(el('p', 'runs-empty-title', '运行记录接口还没上线'))
      box.append(
        el(
          'p',
          'hint',
          `这里要读 GET /api/graphs/<uuid>/runs，平台还没提供（${record.message || 'HTTP 404'}）。` +
            '接口上线后展开这张图就会自动出现记录。',
        ),
      )
      box.append(button('重试', () => loadRuns(uuid, { reset: true })))
      view.runs.append(box)
      return
    }

    if (!record.items.length) {
      view.runs.append(el('p', 'empty small', '这张图还没有运行记录。执行一次后这里会出现记录。'))
      if (record.status === 'loading') view.runsHint.textContent = '刷新中…'
      return
    }

    const head = el('div', 'runs-head')
    head.append(el('span', '', '状态'), el('span', '', '开始时间'), el('span', '', '耗时'), el('span', '', 'run_id'))
    view.runs.append(head)
    record.items.forEach((item, index) => view.runs.append(buildRunRow(view, item, index)))
    if (record.hasMore) {
      const last = [...record.items].reverse().find((item) => item.runId)
      view.runs.append(
        button(
          '加载更早的记录',
          () => {
            if (last) loadRuns(uuid, { before: last.runId })
          },
        ),
      )
    }
    view.runsHint.textContent = record.status === 'loading' ? '刷新中…' : `共 ${record.items.length} 条`
    syncRunRows(view)
    restoreScroll(view)
  }

  function buildRunRow(view, item, index) {
    const key = item.runId || `row-${index}`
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

    const collapse = el('div', 'collapse run-collapse')
    const inner = el('div', 'collapse-inner')
    const detail = el('div', 'run-detail')
    inner.append(detail)
    collapse.append(inner)
    collapse.inert = true
    collapse.setAttribute('aria-hidden', 'true')
    row.addEventListener('click', () => toggleRun(view, key))

    wrap.append(row, collapse)
    view.runNodes.set(key, { row, collapse, detail, item, key })
    return wrap
  }

  function toggleRun(view, key) {
    const current = state.openRuns.get(view.uuid)
    if (current === key) state.openRuns.delete(view.uuid)
    else state.openRuns.set(view.uuid, key)
    syncRunRows(view)
  }

  function syncRunRows(view) {
    const openKey = state.openRuns.get(view.uuid)
    for (const node of view.runNodes.values()) {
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
      ensureRunDetail(view.uuid, node.item.runId)
      renderRunDetailFor(view.uuid, node.item.runId)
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
      const message = explainFailure(result)
      state.runDetails.set(
        key,
        result.status === 404 ? { status: 'missing', message } : { status: 'error', message },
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
    const view = state.views.get(uuid)
    if (!view) return
    const node = view.runNodes.get(runId)
    if (!node) return
    const record = state.runDetails.get(detailKey(uuid, runId)) || { status: 'loading' }
    node.detail.replaceChildren(buildRunDetailBody(uuid, runId, record))
    restoreScroll(view)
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
      fragment.append(button('重试', () => {
        state.runDetails.delete(detailKey(uuid, runId))
        ensureRunDetail(uuid, runId)
      }))
      return fragment
    }
    fragment.append(el('p', 'note muted', '正在读取记录…'))
    return fragment
  }

  function buildRunRecord(uuid, runId, run) {
    const fragment = document.createDocumentFragment()

    const facts = el('div', 'run-facts')
    const info = runStatusInfo(run.status)
    facts.append(el('span', `badge badge-tone-${info.tone}`, info.label))
    facts.append(el('span', '', `开始 ${formatTime(run.startedText)}`))
    facts.append(el('span', '', `耗时 ${formatDuration(run.duration)}`))
    const idFact = el('span')
    idFact.append(document.createTextNode('run_id '))
    idFact.append(el('code', '', run.runId || '—'))
    facts.append(idFact)
    if (run.label) {
      const labelFact = el('span')
      labelFact.append(document.createTextNode('标签 '))
      labelFact.append(el('code', '', run.label))
      facts.append(labelFact)
    }
    if (run.source) {
      const sourceFact = el('span')
      sourceFact.append(document.createTextNode('来源 '))
      sourceFact.append(el('code', '', run.source))
      facts.append(sourceFact)
    }
    fragment.append(facts)

    if (run.newer) {
      fragment.append(
        el('p', 'note', `这条记录来自更新的版本（v${run.version}），只显示认得的字段。`),
      )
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

  // -- 本页执行结果（原详情里的那套，搬进面板） --------------------------
  function renderPanelResult(view, detail) {
    const uuid = view.uuid
    const live = state.lastRun && state.lastRun.uuid === uuid ? state.lastRun.result : null
    const last = detail.last_result || null
    const box = view.result
    const idle = view.resultIdle

    // 轮询每 2 秒都会走一遍这里：内容没变就别重建 DOM（会打断 <details> 与滚动）
    const key = live
      ? `live:${state.lastRun.seq}`
      : last
        ? `last:${last.run_id || ''}:${String(last.ok)}:${String(last.truncated)}`
        : 'none'
    if (view.resultKey === key) return
    view.resultKey = key

    if (!live && !last) {
      box.hidden = true
      idle.hidden = false
      return
    }
    box.hidden = false
    idle.hidden = true

    view.resultErrors.replaceChildren()
    view.resultNodes.replaceChildren()

    if (live) {
      const flow = live.flow || {}
      view.resultLine.textContent =
        `本次执行${live.ok ? '成功' : '失败'} · 用时 ${formatDuration(flow.duration_ms)}` +
        ` · run_id ${flow.run_id ?? '—'} · 引擎 ${flow.engine ?? '—'}`
      view.resultTruncated.hidden = !live.truncated
      view.resultRawTitle.textContent = '本次执行结果 JSON'
      for (const message of live.errors || []) {
        view.resultErrors.append(el('li', '', summarize(message, 300)))
      }
      for (const node of orderNodes(live.nodes, live.order)) {
        view.resultNodes.append(renderNode(node))
      }
      if (!view.resultNodes.children.length) {
        view.resultNodes.append(el('li', 'node-none', '这次执行没有返回节点结果。'))
      }
      setRawJson(view, live)
      return
    }

    view.resultLine.textContent =
      `最近一次：${last.ok ? '成功' : '失败'} · 用时 ${formatDuration(last.duration_ms)}` +
      ` · run_id ${last.run_id ?? '—'}（平台只保存摘要；完整节点结果要在本页执行一次）`
    view.resultTruncated.hidden = true
    view.resultRawTitle.textContent = '最近执行摘要 JSON'
    setRawJson(view, last)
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

  function setRawJson(view, payload) {
    let text
    try {
      text = JSON.stringify(payload, null, 2)
    } catch {
      text = '（结果无法序列化）'
    }
    view.resultJson.textContent =
      text.length > RAW_JSON_LIMIT ? `${text.slice(0, RAW_JSON_LIMIT)}\n…（JSON 过长，已截断显示）` : text
  }

  // -- 操作 --------------------------------------------------------------
  async function runGraph(uuid) {
    if (state.running.has(uuid)) return
    state.running.add(uuid)
    render()
    notify('info', `正在执行：${uuid}`)
    schedule()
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
      notify('error', `执行失败：${err.message}`)
    } finally {
      state.running.delete(uuid)
      render()
      // 第三种拉运行记录的时机：该图执行结束
      if (state.detailUuid === uuid) loadRuns(uuid, { reset: true })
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
      if (state.detailUuid === uuid) state.detailUuid = ''
      const view = state.views.get(uuid)
      if (view) {
        view.el.remove()
        state.views.delete(uuid)
      }
      forgetGraph(uuid)
      notify('success', `已删除「${label}」`)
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

  // -- 绑定 --------------------------------------------------------------
  $('refresh').addEventListener('click', () => refresh())
  $('submit').addEventListener('click', () => $('zip').click())
  $('zip').addEventListener('change', submitFile)
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh()
  })

  $('curl-example').textContent =
    `curl -X POST --data-binary @graph.zip -H "Content-Type: application/zip" ` +
    `${window.location.origin}/api/graphs`

  renderMockBanner()
  if (mock.runs || mock.flow) {
    console.info('[wfplatform] MOCK 模式：', { 'mock-runs': mock.runs, 'mock-flow': mock.flow })
  }
  refresh()
}

if (typeof window !== 'undefined' && typeof document !== 'undefined') boot()
