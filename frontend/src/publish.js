/** 发布到运行平台（Studio 的 POST /api/publish）的纯逻辑：能不能发、响应怎么给界面看。 */

import { payloadErrors } from './api.js'

/**
 * 发布闸门：按钮能不能点（ok）+ 按钮提示（hint）。
 * 要有已经保存好的流程图；保存中、发布中都不行。发布打包的是磁盘上的文件，
 * 所以磁盘被外部改动（或删除）时也不能发——否则发出去的是别人改过/已经不存在的版本，
 * 和编辑器里看到的不一致。提示按「没图 → dirty → 磁盘删除 → 磁盘改动」的优先级取第一条。
 */
export function publishState(doc, flags = {}) {
  const {
    dirty = false,
    saving = false,
    publishing = false,
    diskChanged = false,
    diskMissing = false,
  } = flags
  const ok = Boolean(
    doc &&
      doc.kind === 'flow' &&
      !dirty &&
      !saving &&
      !publishing &&
      !diskChanged &&
      !diskMissing,
  )
  let hint
  if (!doc || doc.kind !== 'flow') hint = '先打开一个流程图再发布'
  else if (dirty) hint = '当前图有未保存的改动，先保存再发布'
  else if (diskMissing) hint = '磁盘上的文件已被删除，先保存重建再发布'
  else if (diskChanged) hint = '磁盘上的文件已被外部修改，先重新加载或保存覆盖再发布'
  else hint = '把当前图和插件发布到运行平台'
  return { ok, hint }
}

/**
 * POST /api/publish 的响应 -> 界面用的结果。
 * ok:true 时 studio 的 check_publish 保证带非空 uuid 与 status，这里不再为缺失兜底；
 * 失败把 errors 拼成一条（没有 errors 时用兜底文案）。
 */
export function publishOutcome(data) {
  if (data && data.ok === true) {
    return { ok: true, uuid: data.uuid, text: `已发布：${data.uuid}（${data.status}）` }
  }
  return { ok: false, uuid: '', text: payloadErrors(data, '发布失败') }
}
