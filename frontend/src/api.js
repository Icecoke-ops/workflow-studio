// 前端调 studio/server.py 的 HTTP 客户端；接口契约见 docs/CONTRACT.md 第 6 节。

import { outputPreview, typeLabel } from './types.js'

const BASE = '/api'

/** 默认超时 30 秒；引擎侧的 /run、/validate、/publish 等服务端上限 300 秒，给 320 秒。 */
export const TIMEOUT_MS = 30_000
export const TIMEOUT_LONG_MS = 320_000
const SLOW_PATHS = new Set(['/validate', '/run', '/publish'])

/** 某个接口的超时档位：慢接口给长时间，其它（含 /debug/start）一律默认 30 秒。 */
export function timeoutFor(path) {
  return SLOW_PATHS.has(path) ? TIMEOUT_LONG_MS : TIMEOUT_MS
}

function timeoutError(path, timeoutMs) {
  const limit = timeoutMs >= 1000 ? `${Math.round(timeoutMs / 1000)} 秒` : `${timeoutMs} 毫秒`
  return new Error(`请求超时（${path}，${limit}）`)
}

/**
 * 发起请求。timeoutMs 只在本地用，不透传给 fetch；调用方传了 signal 时与超时信号合并，
 * 谁先 abort 听谁的——超时给中文超时文案，其它 abort 仍按连接失败处理。
 */
export async function request(
  path,
  { timeoutMs = timeoutFor(path), signal: outerSignal, ...options } = {},
) {
  const controller = new AbortController()
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeoutMs)
  const forwardAbort = () => controller.abort()
  if (outerSignal?.aborted) controller.abort()
  else outerSignal?.addEventListener('abort', forwardAbort, { once: true })

  try {
    let res
    try {
      res = await fetch(BASE + path, {
        headers: { 'Content-Type': 'application/json' },
        ...options,
        signal: controller.signal,
      })
    } catch (err) {
      if (timedOut) throw timeoutError(path, timeoutMs)
      throw new Error(`无法连接后端（${path}）：${err.message}`)
    }

    const text = await res.text().catch((err) => {
      if (timedOut) throw timeoutError(path, timeoutMs)
      throw err
    })
    let data = null
    if (text) {
      try {
        data = JSON.parse(text)
      } catch {
        throw new Error(`后端返回的不是 JSON（HTTP ${res.status}）：${text.slice(0, 200)}`)
      }
    }
    if (!res.ok) {
      const detail = data && Array.isArray(data.errors) ? data.errors.join('；') : ''
      throw new Error(detail || `HTTP ${res.status}`)
    }
    return data ?? {}
  } finally {
    clearTimeout(timer)
    outerSignal?.removeEventListener('abort', forwardAbort)
  }
}

/** 业务失败载荷（200 + ok:false）里的 errors 拼成人话；没有可用 errors 时用 fallback。 */
export function payloadErrors(data, fallback = '接口返回失败') {
  const errors = data && Array.isArray(data.errors) ? data.errors.filter(Boolean) : []
  return errors.join('；') || fallback
}

/** 运行资源用量的一行文案：CPU 换成秒（1 位小数）、内存取整；没有数据返回空串，调用方据此不渲染。 */
export function runResourcesText(resources) {
  if (!resources) return ''
  const cpu = (resources.cpu_ms / 1000).toFixed(1)
  return `资源：CPU ${cpu}s · 峰值内存 ${Math.round(resources.peak_rss_mb)} MB · pid ${resources.pid}`
}

/** ``std_1.0@table`` -> ``std@table``（与 iceengine.registry.short_type 一致）。 */
function shortType(typeId) {
  if (!typeId) return '?'
  const text = String(typeId)
  const at = text.indexOf('@')
  if (at < 0) return text
  const head = text.slice(0, at)
  const name = text.slice(at + 1)
  const cut = head.lastIndexOf('_')
  return `${cut > 0 ? head.slice(0, cut) : head}@${name}`
}

function normalizePlugins(data) {
  const typeLabels = {}
  const typeDescs = {}

  // 标准类型的显示名在 types.js 里定（std@array -> 数组），其它类型沿用后端短标签
  const label = (typeId, fallback) => typeLabel(typeId, fallback || shortType(typeId))

  const plugins = (data.plugins || []).map((plugin) => {
    for (const entry of plugin.types || []) {
      typeDescs[entry.id] = entry.desc
      typeLabels[entry.id] = label(entry.id)
    }

    const components = (plugin.components || []).map((component) => {
      const inputs = {}
      for (const [port, spec] of Object.entries(component.input_schema || {})) {
        const types = spec.types || []
        const labels = types.map((typeId, index) => {
          const text = label(typeId, spec.type_labels?.[index])
          typeLabels[typeId] = text
          return text
        })
        inputs[port] = types.length ? { ...spec, type_labels: labels } : spec
      }
      const outputs = {}
      for (const [port, spec] of Object.entries(component.output_schema || {})) {
        if (!spec.type) {
          outputs[port] = spec
          continue
        }
        const text = label(spec.type, spec.type_label)
        typeLabels[spec.type] = text
        outputs[port] = { ...spec, type_label: text }
      }
      return { plugin: plugin.name, ...component, input_schema: inputs, output_schema: outputs }
    })

    return { ...plugin, components }
  })

  return { plugins, typeLabels, typeDescs }
}

export async function fetchHealth() {
  return request('/health')
}

export async function fetchPlugins() {
  return normalizePlugins(await request('/plugins'))
}

export async function validateWorkflow(workflow) {
  return request('/validate', {
    method: 'POST',
    body: JSON.stringify({ workflow }),
  })
}

export async function runWorkflow(workflow) {
  const data = await request('/run', {
    method: 'POST',
    body: JSON.stringify({ workflow }),
  })
  const nodes = data.nodes.map((node) => ({
    ...node,
    failed: node.error !== null,
    outputs: Object.entries(node.outputs).map(([port, value]) => ({ port, text: outputPreview(value) })),
  }))
  return {
    ...data,
    nodes,
    failedIds: nodes.filter((node) => node.failed).map((node) => node.id),
  }
}

/** 起一个调试子进程；返回 {ok, session, port, token}。契约见 §6.1。 */
export async function startDebugSession(workflow) {
  return request('/debug/start', {
    method: 'POST',
    body: JSON.stringify({ workflow }),
  })
}

/** 关掉调试会话（Studio 负责退子进程）。 */
export async function stopDebugSession(session) {
  return request('/debug/stop', {
    method: 'POST',
    body: JSON.stringify({ session }),
  })
}

/** 当前项目：{ok, root, name, launcher, plugins, skipped}。 */
export async function fetchProject() {
  return request('/project')
}

/** 把项目内的图发布到运行平台：{ok, errors, uuid, status}。flow 是项目内相对路径。 */
export async function publishFlow(flow) {
  return request('/publish', {
    method: 'POST',
    body: JSON.stringify({ flow }),
  })
}

/** 列项目内一层目录；path 是项目内相对路径，'' 表示项目根。 */
export async function fetchTree(path = '') {
  return request(`/tree?path=${encodeURIComponent(path)}`)
}

/** 读项目内文本文件：{ok, path, kind, text, size}。 */
export async function fetchFile(path) {
  return request(`/file?path=${encodeURIComponent(path)}`)
}

/** 文件版本：{ok, path, kind:"file"|"missing"|"dir", size, mtime_ns}，用于发现外部改动。 */
export async function statFile(path) {
  return request(`/stat?path=${encodeURIComponent(path)}`)
}

/** 新建或覆盖文本文件。 */
export async function writeFile(path, text) {
  return request('/file', {
    method: 'POST',
    body: JSON.stringify({ path, text }),
  })
}

export async function makeDir(path) {
  return request('/mkdir', {
    method: 'POST',
    body: JSON.stringify({ path }),
  })
}

export async function renamePath(path, newName) {
  return request('/rename', {
    method: 'POST',
    body: JSON.stringify({ path, new_name: newName }),
  })
}

export async function deletePath(path) {
  return request('/delete', {
    method: 'POST',
    body: JSON.stringify({ path }),
  })
}
