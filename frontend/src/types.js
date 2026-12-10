/** 标准类型（iceengine/stdtypes.py）在界面上的名字、配色与结果预览；其它类型回退到后端给的标签。 */

const PALETTE = [
  '#409eff',
  '#67c23a',
  '#e6a23c',
  '#f56c6c',
  '#9b59b6',
  '#16a085',
  '#d35400',
  '#2c3e50',
  '#c0392b',
  '#2980b9',
  '#8e44ad',
  '#b8860b',
]

const STD_LABELS = {
  table: '表格',
  array: '数组',
  model: '模型',
  number: '数值',
  string: '字符串',
  boolean: '布尔值',
}

// 标准类型配色固定，换顺序/加减插件都不变；数组用洋红，和调色板里的蓝/绿/橙/红/紫/青都分得开
const STD_COLORS = {
  table: '#409eff',
  array: '#d81b60',
  model: '#9b59b6',
  number: '#67c23a',
  string: '#e6a23c',
  boolean: '#f56c6c',
}

/** ``std_1.0@array`` -> ``array``；只认标准类型前缀，第三方的同名类型不算。 */
function stdShort(typeId) {
  const match = /^std_[^@]+@(.+)$/.exec(String(typeId || ''))
  return match ? match[1] : ''
}

/** 类型 ID 的显示名：标准类型用中文名，其它用后端给的短标签，都没有就用 ID 本身。 */
export function typeLabel(typeId, fallback = '') {
  const short = stdShort(typeId)
  return (short && STD_LABELS[short]) || fallback || String(typeId || '')
}

/** 类型 ID -> 颜色：标准类型色固定，其余按排序后的顺序取调色板，跳过已经占用的颜色。 */
export function typeColorMap(typeIds) {
  const ids = [...new Set((Array.isArray(typeIds) ? typeIds : []).filter(Boolean))].sort()
  const colors = {}
  const used = new Set()
  for (const typeId of ids) {
    const short = stdShort(typeId)
    if (!short || !STD_COLORS[short]) continue
    colors[typeId] = STD_COLORS[short]
    used.add(STD_COLORS[short])
  }
  let cursor = 0
  for (const typeId of ids) {
    if (colors[typeId]) continue
    let color = PALETTE[cursor % PALETTE.length]
    // 调色板用光后只能重复，别在这里无限找
    for (let step = 0; step < PALETTE.length && used.has(color); step += 1) {
      cursor += 1
      color = PALETTE[cursor % PALETTE.length]
    }
    colors[typeId] = color
    used.add(color)
    cursor += 1
  }
  return colors
}

/** 运行结果里一个端口的预览：引擎序列化的表格/数组只报形状，不把整份数据摊到面板里。 */
export function outputPreview(value) {
  if (value === null || value === undefined) return 'null'
  if (typeof value !== 'object') return String(value)
  if (Array.isArray(value)) return JSON.stringify(value)
  const cut = value.truncated ? '（已截断）' : ''
  if (value.type === 'DataFrame') {
    const columns = Array.isArray(value.columns) ? value.columns.length : 0
    return `DataFrame ${value.rows} 行 × ${columns} 列${cut}`
  }
  if (value.type === 'Series') return `Series ${value.length} 项${cut}`
  if (value.type === 'ndarray') {
    const shape = Array.isArray(value.shape) ? value.shape.join(' × ') : '?'
    return `ndarray ${shape}${value.dtype ? ` · ${value.dtype}` : ''}${cut}`
  }
  if (value.type === 'repr') return String(value.value)
  return JSON.stringify(value)
}
