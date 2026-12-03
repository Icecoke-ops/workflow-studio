/** 发布到运行平台（Studio 的 POST /api/publish）的纯逻辑：能不能发、响应怎么给界面看。 */

import { payloadErrors } from './api.js'

/** 发布按钮能不能点：要有已经保存好的流程图；保存中、发布中也都不行。 */
export function canPublishFlow(doc, flags = {}) {
  const { dirty = false, saving = false, publishing = false } = flags
  return Boolean(doc && doc.kind === 'flow' && !dirty && !saving && !publishing)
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
