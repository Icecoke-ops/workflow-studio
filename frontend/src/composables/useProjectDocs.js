import { computed, nextTick, provide, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

import { fetchFile, fetchProject, payloadErrors, writeFile } from '../api.js'
import { draftIssues, draftIssueText } from '../configDrafts.js'
import { isFlowPath, normalizePath, titleFromPath } from '../documents.js'
import { useFileSync, versionFromSave } from '../fileWatch.js'
import { normalizeProject } from '../project.js'
import { envError } from '../workflow.js'

/**
 * 项目与文档：项目信息、单文档的打开/重载/保存/重命名/删除，磁盘改动轮询，
 * 以及参数表单 JSON 草稿的 provide 登记表（保存前用来阻断丢内容的写盘）。
 */
export function useProjectDocs({
  buildWorkflow,
  contentSignature,
  applyWorkflow,
  resetCanvas,
  missingCount,
  workflowEnv,
  graphRef,
  pluginsReady,
  stopDebug,
  onApplied,
}) {
  // ---- 参数表单里未解析成功的 JSON 草稿（按表单实例登记，保存前按节点汇总） ----
  const configDraftEntries = reactive({})
  provide('configDrafts', {
    report(key, entry) {
      configDraftEntries[key] = entry
    },
    clear(key) {
      delete configDraftEntries[key]
    },
  })

  // ---- 项目与文档（当前只允许一个文档，结构上按多标签留） ------------------
  const project = ref(null) // { root, name, launcher }
  const projectDegraded = ref(false)
  const projectErrors = ref([])
  const docs = ref([])
  const activeId = ref(null)
  const saving = ref(false)

  const activeDoc = computed(() => docs.value.find((doc) => doc.id === activeId.value) || null)

  const dirty = computed(() => {
    const doc = activeDoc.value
    return Boolean(doc && doc.kind === 'flow' && doc.savedSignature !== contentSignature.value)
  })

  // ---- 项目 --------------------------------------------------------------

  /** 项目为空或不可用：清掉顶栏项目信息和降级状态。 */
  function clearProject() {
    project.value = null
    projectDegraded.value = false
    projectErrors.value = []
  }

  async function loadProject() {
    let data
    try {
      data = await fetchProject()
    } catch (err) {
      clearProject()
      ElMessage.error(`读取项目失败：${err.message}`)
      return
    }
    const info = normalizeProject(data)
    if (!info) {
      clearProject()
      ElMessage.error('读取项目失败：后端没有返回项目根目录')
      return
    }
    project.value = info.project
    projectDegraded.value = info.degraded
    projectErrors.value = info.errors
    // skipped 多数是「子目录不是插件」（正常情况），少数是宽容模式下加载失败的插件；中性提示，不报警
    if (data.skipped?.length) {
      const names = data.skipped.map((item) => item.file).filter(Boolean)
      const shown = names.slice(0, 3).join('、')
      const more = names.length > 3 ? ' 等' : ''
      ElMessage.info(`跳过 ${data.skipped.length} 项：${shown}${more}`)
    }
  }

  async function confirmDiscard() {
    if (!dirty.value) return true
    try {
      await ElMessageBox.confirm('当前流程图有未保存的修改，继续会丢失这些修改。', '未保存的修改', {
        type: 'warning',
        confirmButtonText: '继续',
        cancelButtonText: '取消',
      })
      return true
    } catch {
      return false
    }
  }

  /** 画布重建后：清掉旧选中、等两帧让 ResizeObserver 量出尺寸再取景。 */
  async function settleGraph() {
    await nextTick()
    // 复用同 id 的 Vue Flow 节点对象时旧的 selected 会残留，显式清一次
    graphRef.value?.clearSelection?.()
    // 新节点要等 ResizeObserver 量出尺寸；等两帧再 fitView，否则 0×0 会 no-op
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    graphRef.value?.fitView?.({ padding: 0.2 })
  }

  /** 文档加载/重载的请求序号：await 之后只认最新一次，旧响应直接丢。 */
  let documentSeq = 0

  /** 读一个 .flow 文件并重建画布；失败只提示、不动画布，返回是否成功。
   *  stillCurrent 在应用内容前再确认一次：快速切文档时旧响应不能盖到新文档上。 */
  async function loadFlowFile(path, action, stillCurrent = () => true) {
    let file
    try {
      file = await fetchFile(path)
      if (!stillCurrent()) return false
      if (file.ok === false) throw new Error(payloadErrors(file))
      if (file.kind !== 'text') {
        throw new Error(file.kind === 'too_large' ? '文件太大，无法打开。' : '不是文本文件。')
      }
    } catch (err) {
      if (!stillCurrent()) return false
      ElMessage.error(`${action}失败：${err.message}`)
      return false
    }
    try {
      if (!stillCurrent()) return false
      applyWorkflow(JSON.parse(file.text))
      // 画布内容已换：运行结果/校验报告/页签属于上一份图，应用后再取签名
      onApplied()
    } catch (err) {
      if (!stillCurrent()) return false
      ElMessage.error(`${action}失败：${err.message}`)
      return false
    }
    return true
  }

  async function openDocument(rawPath) {
    const path = normalizePath(rawPath)
    if (!path) return
    if (activeDoc.value?.path === path) {
      // 已经停在这份文档上：再点一次表示"就留在这里"，作废还在路上的别的文档加载
      documentSeq += 1
      return
    }
    // 插件还没回来就打开流程图，整张图会先被读成占位节点；宁可让用户等一瞬
    if (isFlowPath(path) && !pluginsReady.value) {
      ElMessage.warning('插件还在加载，请稍候再打开流程图')
      return
    }
    const mine = ++documentSeq
    if (!(await confirmDiscard())) return
    if (mine !== documentSeq) return
    await stopDebug()
    if (mine !== documentSeq) return

    if (!isFlowPath(path)) {
      // 非流程图不在这里取内容：TextViewer 自己加载并轮询，binary/too_large 由它提示
      docs.value = [{ id: path, path, title: titleFromPath(path), kind: 'text' }]
      activeId.value = path
      return
    }

    if (!(await loadFlowFile(path, '打开', () => mine === documentSeq))) return
    // 签名取「载入完成」这一刻：下面还要等两帧，期间画布若被改动不能算进已保存
    const doc = {
      id: path,
      path,
      title: titleFromPath(path),
      kind: 'flow',
      savedSignature: contentSignature.value,
    }
    docs.value = [doc]
    activeId.value = path
    await settleGraph()
  }

  /** 磁盘上的文件被外部改过：重新读回来重建画布，并清掉 dirty。 */
  async function reloadDocument() {
    const doc = activeDoc.value
    if (!doc || doc.kind !== 'flow') return
    const mine = ++documentSeq
    await stopDebug()
    if (mine !== documentSeq) return
    if (!(await loadFlowFile(doc.path, '重新加载', () => mine === documentSeq))) return
    if (activeDoc.value !== doc || mine !== documentSeq) return
    doc.savedSignature = contentSignature.value
    await settleGraph()
    if (activeDoc.value === doc && mine === documentSeq) markDiskSynced()
  }

  async function saveDocument() {
    const doc = activeDoc.value
    if (!doc || doc.kind !== 'flow' || saving.value) return
    saving.value = true
    try {
      // 表单里还没解析成功的 JSON 草稿：写盘等于把用户刚输入的内容丢掉，先拦住
      const draftProblem = draftIssueText(draftIssues(configDraftEntries))
      if (draftProblem) {
        ElMessage.error(draftProblem)
        return
      }
      const problem = envError(workflowEnv.value)
      if (problem) {
        ElMessage.error(problem)
        return
      }
      if (diskMissing.value) {
        try {
          await ElMessageBox.confirm(
            '磁盘上的文件已被删除，保存会重新创建它。是否继续？',
            '文件已不存在',
            { type: 'warning', confirmButtonText: '重新创建', cancelButtonText: '取消' },
          )
        } catch {
          return
        }
      } else if (diskChanged.value) {
        try {
          await ElMessageBox.confirm(
            '磁盘上的文件已被外部修改，保存会用编辑器里的内容覆盖它。是否继续？',
            '文件已被外部修改',
            { type: 'warning', confirmButtonText: '覆盖', cancelButtonText: '取消' },
          )
        } catch {
          return
        }
      }
      if (activeDoc.value !== doc) return
      // 签名和正文取同一份快照：await 期间用户再拖节点/改配置，那些改动没写进文件，不能标成已保存
      const workflow = buildWorkflow()
      const signature = JSON.stringify(workflow)
      const data = await writeFile(doc.path, `${JSON.stringify(workflow, null, 2)}\n`)
      if (data.ok === false) throw new Error(payloadErrors(data))
      doc.savedSignature = signature
      // 保存期间可能已经切走文档：版本基线只回填给还在前台的那一份，别记到别人头上
      if (activeDoc.value === doc) markDiskSynced(versionFromSave(data))
      ElMessage.success(
        missingCount.value
          ? `已保存 ${doc.title}（${missingCount.value} 个组件未加载，其参数与连线已按原样保留）`
          : `已保存 ${doc.title}`,
      )
    } catch (err) {
      ElMessage.error(`保存失败：${err.message}`)
    } finally {
      saving.value = false
    }
  }

  async function closeProject() {
    if (!project.value) return
    if (!(await confirmDiscard())) return
    const launcher = project.value.launcher
    if (!launcher) {
      ElMessage.warning('当前项目没有 launcher 地址，无法关闭。')
      return
    }
    const sep = launcher.includes('?') ? '&' : '?'
    window.location.href = `${launcher}${sep}close=${encodeURIComponent(project.value.root)}`
  }

  function openLauncher() {
    if (project.value?.launcher) window.open(project.value.launcher, '_blank')
  }

  function onPathRenamed({ from, to }) {
    const doc = activeDoc.value
    if (!doc) return
    const oldPath = normalizePath(from)
    const newPath = normalizePath(to)
    let next = ''
    if (doc.path === oldPath) next = newPath
    else if (doc.path.startsWith(`${oldPath}/`)) next = `${newPath}${doc.path.slice(oldPath.length)}`
    if (!next) return
    doc.path = next
    doc.id = next
    doc.title = titleFromPath(next)
    activeId.value = next
  }

  function onPathDeleted(path) {
    const doc = activeDoc.value
    if (!doc || doc.path !== normalizePath(path)) return
    void stopDebug()
    resetCanvas()
    onApplied()
    docs.value = []
    activeId.value = null
  }

  // 流程图文档才轮询磁盘版本；未保存的改动会在重载确认里明说会丢
  const {
    changed: diskChanged,
    missing: diskMissing,
    reload: reloadFromDisk,
    markSynced: markDiskSynced,
  } = useFileSync(
    () => (activeDoc.value?.kind === 'flow' ? activeDoc.value.path : ''),
    reloadDocument,
    { canReload: () => !dirty.value, confirmDiscard },
  )

  return {
    project,
    projectDegraded,
    projectErrors,
    docs,
    activeId,
    saving,
    activeDoc,
    dirty,
    confirmDiscard,
    loadProject,
    clearProject,
    openLauncher,
    openDocument,
    reloadDocument,
    saveDocument,
    closeProject,
    onPathRenamed,
    onPathDeleted,
    diskChanged,
    diskMissing,
    reloadFromDisk,
    markDiskSynced,
  }
}
