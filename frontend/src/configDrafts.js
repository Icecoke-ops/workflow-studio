/** 参数表单里 JSON 草稿的登记与汇总：ConfigForm 上报、App 保存前检查。
 *  纯函数，不 import Vue；登记表本身由 App 用 reactive({}) 持有。 */

/** 登记表 -> 逐项问题列表；entries 以表单实例为键，同一节点可能有多块表单。 */
export function draftIssues(entries) {
  const issues = []
  for (const entry of Object.values(entries || {})) {
    if (!entry || !Array.isArray(entry.fields)) continue
    for (const field of entry.fields) {
      issues.push({
        nodeId: entry.nodeId || '',
        nodeTitle: entry.nodeTitle || entry.nodeId || '未命名节点',
        field: field.name || '',
        fieldLabel: field.label || field.name || '参数',
        message: field.message || '',
      })
    }
  }
  return issues
}

/** 保存被阻断时给人看的一句话：指出节点与参数；多处时附带总数。 */
export function draftIssueText(issues) {
  if (!Array.isArray(issues) || !issues.length) return ''
  const first = issues[0]
  const extra = issues.length > 1 ? `（共 ${issues.length} 处）` : ''
  const reason = first.message ? `：${first.message}` : ''
  return `节点「${first.nodeTitle}」的参数「${first.fieldLabel}」不是合法 JSON${extra}${reason}`
}
