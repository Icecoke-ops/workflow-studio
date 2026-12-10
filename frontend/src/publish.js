/** 发布到运行平台（Studio 的 POST /api/publish）的纯逻辑：能不能发、响应怎么给界面看。 */

import { payloadErrors } from './api.js'

/**
 * 发布按钮能不能点：要有已经保存好的流程图；保存中、发布中都不行。
 * 发布打包的是磁盘上的文件，所以磁盘被外部改动（或删除）时也不能发——
 * 否则发出去的是别人改过/已经不存在的版本，和编辑器里看到的不一致。
 */
export function canPublishFlow(doc, flags = {}) {
  const {
    dirty = false,
    saving = false,
    publishing = false,
    diskChanged = false,
    diskMissing = false,
  } = flags
  return Boolean(
    doc &&
      doc.kind === 'flow' &&
      !dirty &&
      !saving &&
      !publishing &&
      !diskChanged &&
      !diskMissing,
  )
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
