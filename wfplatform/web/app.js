'use strict'

// 轮询：有图在初始化、或本页面正在执行时快轮询；全部静止后放慢，避免空转。
// 页面隐藏时完全不发请求，切回前台立刻刷一次。
const POLL_FAST_MS = 2000
const POLL_IDLE_MS = 10000

// 详情里的原始 JSON 超过这个长度就只显示前面一段（结果本身可能接近 1 MB）
const RAW_JSON_LIMIT = 200000

// ---- 纯函数（Node 里可直接取值跑单测，不依赖 DOM） ----------------------

/** 状态 -> 徽章文案与配色档位；未知状态原样显示，不假装它是正常态。 */
function statusInfo(status) {
  switch (status) {
    case 'pending':
      return { label: '待初始化', tone: 'pending' }
    case 'initializing':
      return { label: '初始化中', tone: 'initializing' }
    case 'ready':
      return { label: '就绪', tone: 'ready' }
    case 'error':
      return { label: '错误', tone: 'error' }
    default:
      return { label: status ? String(status) : '未知', tone: 'pending' }
  }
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

// ---- 页面 ---------------------------------------------------------------

function boot() {
  const $ = (id) => document.getElementById(id)

  const state = {
    graphs: [], // GET /api/graphs 的原始条目（只有 uuid/name/created_at/status）
    details: new Map(), // uuid -> GET /api/graphs/{uuid}，用来补 error 与 last_result
    running: new Set(), // 本页面正在执行的 uuid
    timer: 0,
    refreshing: false,
    detailUuid: '',
    lastRun: null, // { uuid, result }：本次页面里最近一次执行结果（平台只存摘要）
    noticeTone: '',
    noticeText: '',
    noticeTimer: 0,
  }

  // -- HTTP --------------------------------------------------------------
  // 默认 15 秒超时；run / init 这类长任务显式传 timeout: 0 关闭超时。
  async function api(path, options = {}) {
    const { timeout = 15000, ...rest } = options
    const controller = new AbortController()
    const timer = timeout > 0 ? window.setTimeout(() => controller.abort(), timeout) : 0
    let response
    try {
      response = await fetch(path, { ...rest, signal: controller.signal })
    } catch (err) {
      throw new Error(
        err && err.name === 'AbortError' ? '请求超时' : `无法连接平台（${err.message}）`,
      )
    } finally {
      window.clearTimeout(timer)
    }
    const text = await response.text()
    let payload = null
    if (text) {
      try {
        payload = JSON.parse(text)
      } catch {
        throw new Error(`响应不是 JSON（HTTP ${response.status}）`)
      }
    }
    if (!response.ok) {
      throw new Error((payload && payload.error) || `HTTP ${response.status}`)
    }
    return payload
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

  /** 列表接口不含 error 与 last_result，逐张补详情；暂时取不到就留上一份，别让卡片闪空。 */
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
    $('graphs').replaceChildren(...state.graphs.map(renderCard))
    const empty = state.graphs.length === 0
    $('graphs').hidden = empty
    $('empty').hidden = !empty
    if (state.detailUuid) renderDetail()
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

  function renderCard(graph) {
    const detail = state.details.get(graph.uuid) || {}
    const running = state.running.has(graph.uuid)
    const info = running ? { label: '执行中', tone: 'initializing' } : statusInfo(graph.status)

    const item = el('li', graph.status === 'error' ? 'card is-error' : 'card')

    const head = el('div', 'card-head')
    const title = el('div', 'card-title')
    title.append(el('span', 'graph-name', graph.name || '(未命名)'))
    title.append(el('span', `badge badge-${info.tone}`, info.label))
    head.append(title)
    const uid = el('div', 'uid')
    uid.append(el('code', 'uuid', graph.uuid))
    uid.append(copyButton(graph.uuid))
    head.append(uid)
    item.append(head)

    const last = detail.last_result
    const meta = el('p', 'card-meta')
    meta.append(el('span', '', `创建 ${formatTime(graph.created_at)}`))
    const lastRow = el('span')
    lastRow.append(document.createTextNode('最近执行 '))
    lastRow.append(el('b', '', last ? formatDuration(last.duration_ms) : '—'))
    meta.append(lastRow)
    item.append(meta)

    const error = detail.error || ''
    if (error) item.append(el('p', 'error-line', summarize(error)))

    const actions = el('div', 'card-actions')
    const runButton = button('执行', () => runGraph(graph.uuid))
    runButton.disabled = running
    actions.append(runButton)
    if (graph.status === 'error' && !running) {
      actions.append(button('重新初始化', () => reinitGraph(graph.uuid)))
    }
    actions.append(button('详情', () => openDetail(graph.uuid)))
    const removeButton = button('删除', () => removeGraph(graph), 'danger')
    removeButton.disabled = running
    actions.append(removeButton)
    item.append(actions)
    return item
  }

  function copyButton(uuid) {
    const node = el('button', 'copy', '复制')
    node.type = 'button'
    node.title = '复制 UUID'
    node.addEventListener('click', async () => {
      const copied = await copyText(uuid)
      notify(copied ? 'success' : 'error', copied ? 'UUID 已复制' : '复制失败，请手动选中 UUID')
    })
    return node
  }

  function renderDetail() {
    const uuid = state.detailUuid
    if (!uuid) return
    const graph = state.graphs.find((item) => item.uuid === uuid) || null
    const detail = state.details.get(uuid) || {}
    const running = state.running.has(uuid)
    const info = running ? { label: '执行中', tone: 'initializing' } : statusInfo(graph && graph.status)

    $('detail-name').textContent = (graph && graph.name) || detail.name || '图详情'
    const badge = $('detail-status')
    badge.className = `badge badge-${info.tone}`
    badge.textContent = info.label
    $('detail-uuid').textContent = uuid
    $('detail-created').textContent = `创建 ${formatTime((graph && graph.created_at) || detail.created_at)}`

    const error = detail.error || ''
    $('detail-error').hidden = !error
    $('detail-error').textContent = error
    $('detail-run').disabled = running
    renderResult(uuid, detail)
  }

  function renderResult(uuid, detail) {
    const live = state.lastRun && state.lastRun.uuid === uuid ? state.lastRun.result : null
    const last = detail.last_result || null
    const box = $('detail-result')
    const idle = $('detail-idle')

    if (!live && !last) {
      box.hidden = true
      idle.hidden = false
      return
    }
    box.hidden = false
    idle.hidden = true

    $('result-errors').replaceChildren()
    $('result-nodes').replaceChildren()

    if (live) {
      const flow = live.flow || {}
      $('result-line').textContent =
        `本次执行${live.ok ? '成功' : '失败'} · 用时 ${formatDuration(flow.duration_ms)}` +
        ` · run_id ${flow.run_id ?? '—'} · 引擎 ${flow.engine ?? '—'}`
      $('result-truncated').hidden = !live.truncated
      $('result-raw-title').textContent = '本次执行结果 JSON'
      for (const message of live.errors || []) {
        $('result-errors').append(el('li', '', summarize(message, 300)))
      }
      for (const node of orderNodes(live.nodes, live.order)) {
        $('result-nodes').append(renderNode(node))
      }
      if (!$('result-nodes').children.length) {
        $('result-nodes').append(el('li', 'node-none', '这次执行没有返回节点结果。'))
      }
      setRawJson(live)
      return
    }

    $('result-line').textContent =
      `最近一次：${last.ok ? '成功' : '失败'} · 用时 ${formatDuration(last.duration_ms)}` +
      ` · run_id ${last.run_id ?? '—'}（平台只保存摘要；完整节点结果要在本页执行一次）`
    $('result-truncated').hidden = true
    $('result-raw-title').textContent = '最近执行摘要 JSON'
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
    const text = JSON.stringify(payload, null, 2)
    $('result-json').textContent =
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
      state.lastRun = { uuid, result }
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

  async function openDetail(uuid) {
    state.detailUuid = uuid
    renderDetail()
    const dialog = $('detail')
    if (!dialog.open) dialog.showModal()
    try {
      state.details.set(uuid, await api(`/api/graphs/${uuid}`))
      renderDetail()
    } catch (err) {
      notify('error', `读取详情失败：${err.message}`)
    }
  }

  async function removeGraph(graph) {
    if (state.running.has(graph.uuid)) {
      notify('error', `正在执行，不能删除：${graph.name || graph.uuid}`)
      return
    }
    const label = graph.name || graph.uuid
    if (
      !window.confirm(
        `删除图「${label}」？\nUUID：${graph.uuid}\n\n常驻进程和图目录会一起删除，不能恢复。`,
      )
    ) {
      return
    }
    try {
      await api(`/api/graphs/${graph.uuid}`, { method: 'DELETE' })
      if (state.detailUuid === graph.uuid) {
        state.detailUuid = ''
        const dialog = $('detail')
        if (dialog.open) dialog.close()
      }
      if (state.lastRun && state.lastRun.uuid === graph.uuid) state.lastRun = null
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
  $('detail-close').addEventListener('click', () => $('detail').close())
  $('detail').addEventListener('close', () => {
    state.detailUuid = ''
  })
  $('detail-run').addEventListener('click', () => {
    if (state.detailUuid) runGraph(state.detailUuid)
  })
  $('detail-copy').addEventListener('click', async () => {
    if (!state.detailUuid) return
    const copied = await copyText(state.detailUuid)
    notify(copied ? 'success' : 'error', copied ? 'UUID 已复制' : '复制失败，请手动选中 UUID')
  })
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh()
  })

  $('curl-example').textContent =
    `curl -X POST --data-binary @graph.zip -H "Content-Type: application/zip" ` +
    `${window.location.origin}/api/graphs`

  refresh()
}

if (typeof window !== 'undefined' && typeof document !== 'undefined') boot()
