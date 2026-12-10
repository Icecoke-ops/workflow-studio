<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'

import ActivityBar from './components/ActivityBar.vue'
import CollapsedRail from './components/CollapsedRail.vue'
import ContextMenu from './components/ContextMenu.vue'
import EnvDrawer from './components/EnvDrawer.vue'
import FileSyncBar from './components/FileSyncBar.vue'
import GraphCanvas from './components/GraphCanvas.vue'
import Palette from './components/Palette.vue'
import ProjectPanel from './components/ProjectPanel.vue'
import TextViewer from './components/TextViewer.vue'
import BottomDock from './components/BottomDock.vue'
import { fetchHealth, fetchPlugins, publishFlow, runWorkflow, validateWorkflow } from './api'
import { canPublishFlow, publishOutcome } from './publish'
import { typeColorMap } from './types'
import { useDebugSession } from './composables/useDebugSession.js'
import { useGraphEditor } from './composables/useGraphEditor.js'
import { usePanelLayout } from './composables/usePanelLayout.js'
import { useProjectDocs } from './composables/useProjectDocs.js'

const plugins = ref([])
const typeDescs = ref({})
const typeColors = ref({})
const graphRef = ref(null)

// ---- 三面板布局（开合 / 尺寸，localStorage 持久化） ---------------------

const { layout, saveLayout, togglePanel, startResize } = usePanelLayout()

let docsApi = null

const graph = useGraphEditor({
  plugins,
  typeDescs,
  typeColors,
  graphRef,
  isFlowOpen: () => docsApi?.activeDoc.value?.kind === 'flow',
})
const {
  nodes,
  canvasEdges,
  contextMenu,
  workflowEnv,
  nodeTypes,
  addNode,
  onConnect,
  onEdgesRemoved,
  onSelectionChange,
  onNodeDragStop,
  copySelection,
  pasteClipboard,
  onCanvasContextMenu,
  onMenuSelect,
  buildWorkflow,
  contentSignature,
  applyWorkflow,
  resetCanvas,
  missingCount,
} = graph

// 插件清单是否已经回来过（成功或失败都算）：启动瞬间不允许把整张图读成占位节点
const pluginsReady = ref(false)
const envDrawerVisible = ref(false)

const leftView = ref('explorer')
const publishing = ref(false)
const publishInfo = ref(null) // 发布结果：{ ok, uuid, text }，显示在顶栏下面的提示条里

const validateReport = ref(null)
const runResult = ref(null)
const validating = ref(false)
const running = ref(false)
const activeTab = ref('validate')
const serverOnline = ref(null)

// ---- 调试会话（协议见 docs/CONTRACT.md §9.6 / §6.1） --------------------

const {
  debugView,
  debugLogs,
  debugError,
  debugStarting,
  debugActive,
  inspectNode,
  stopDebug,
  toggleDebug,
  continueDebug,
  stopDebugExecution,
} = useDebugSession({
  buildWorkflow,
  nodes,
  setComponentDecorator: graph.setComponentDecorator,
  refreshComponentDecorations: graph.refreshComponentDecorations,
  layout,
  saveLayout,
  activeTab,
})

// ---- 项目与文档（当前只允许一个文档，结构上按多标签留） ------------------

/** 换了一份图：校验报告/运行结果/页签都还属于上一份，回到初始状态。 */
function onApplied() {
  validateReport.value = null
  runResult.value = null
  activeTab.value = 'validate'
}

const projectApi = useProjectDocs({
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
})
docsApi = projectApi

const {
  project,
  projectDegraded,
  projectErrors,
  activeDoc,
  saving,
  dirty,
  loadProject,
  openLauncher,
  openDocument,
  saveDocument,
  closeProject,
  onPathRenamed,
  onPathDeleted,
  diskChanged,
  diskMissing,
  reloadFromDisk,
} = projectApi

// 发布打包的是磁盘上的文件：有未保存改动、磁盘被外部改动/删除、正在保存或正在发布时都不让点
const canPublish = computed(() =>
  canPublishFlow(activeDoc.value, {
    dirty: dirty.value,
    saving: saving.value,
    publishing: publishing.value,
    diskChanged: diskChanged.value,
    diskMissing: diskMissing.value,
  }),
)

const publishHint = computed(() => {
  const doc = activeDoc.value
  if (!doc || doc.kind !== 'flow') return '先打开一个流程图再发布'
  if (dirty.value) return '当前图有未保存的改动，先保存再发布'
  if (diskMissing.value) return '磁盘上的文件已被删除，先保存重建再发布'
  if (diskChanged.value) return '磁盘上的文件已被外部修改，先重新加载或保存覆盖再发布'
  return '把当前图和插件发布到运行平台'
})

function onBeforeUnload(event) {
  if (!dirty.value) return
  event.preventDefault()
  event.returnValue = ''
}

function onWindowKeydown(event) {
  if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === 's') {
    event.preventDefault()
    void saveDocument()
  }
}

// ---- 工具栏动作 --------------------------------------------------------

async function doValidate() {
  validating.value = true
  try {
    validateReport.value = await validateWorkflow(buildWorkflow())
  } catch (err) {
    validateReport.value = { ok: false, errors: [err.message], warnings: [], order: [] }
  } finally {
    validating.value = false
    activeTab.value = 'validate'
  }
}

function markFailedNodes(failedIds) {
  const failed = new Set(failedIds || [])
  for (const node of nodes.value) {
    node.data.failed = failed.has(node.id)
  }
}

async function doRun() {
  running.value = true
  runResult.value = null
  try {
    runResult.value = await runWorkflow(buildWorkflow())
  } catch (err) {
    runResult.value = {
      ok: false,
      errors: [err.message],
      warnings: [],
      order: [],
      nodes: [],
      resources: null,
      failedIds: [],
    }
  } finally {
    running.value = false
    activeTab.value = 'run'
    markFailedNodes(runResult.value?.failedIds)
  }
}

async function doPublish() {
  const doc = activeDoc.value
  if (!doc || !canPublish.value) return
  publishing.value = true
  publishInfo.value = null
  try {
    publishInfo.value = publishOutcome(await publishFlow(doc.path))
  } catch (err) {
    // 报文错误（400）与网络错误：错误消息本身就是给人看的
    publishInfo.value = { ok: false, uuid: '', text: err.message }
  } finally {
    publishing.value = false
  }
}

async function copyPublishUuid() {
  const uuid = publishInfo.value?.uuid
  if (!uuid) return
  try {
    await navigator.clipboard.writeText(uuid)
    ElMessage.success('uuid 已复制')
  } catch {
    ElMessage.warning('复制失败，请手动选中 uuid')
  }
}

// ---- 后端连接 ----------------------------------------------------------

async function checkHealth() {
  try {
    await fetchHealth()
    serverOnline.value = true
  } catch {
    serverOnline.value = false
  }
}

async function loadPlugins() {
  try {
    const data = await fetchPlugins()
    plugins.value = data.plugins
    typeDescs.value = data.typeDescs
    typeColors.value = typeColorMap(Object.keys(data.typeLabels))
  } catch (err) {
    ElMessage.error(`加载插件失败：${err.message}（确认项目服务仍在运行）`)
  } finally {
    // 失败也算"加载结束"：能力集会以缺失组件的形式体现在图上，保存时原样保留
    pluginsReady.value = true
  }
}

onMounted(async () => {
  window.addEventListener('beforeunload', onBeforeUnload)
  window.addEventListener('keydown', onWindowKeydown)
  await Promise.all([loadProject(), loadPlugins(), checkHealth()])
})

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', onBeforeUnload)
  window.removeEventListener('keydown', onWindowKeydown)
})
</script>

<template>
  <div class="app">
    <header class="topbar">
      <div class="brand">工作流编辑器</div>

      <div v-if="project" class="project-chip" :title="project.root">{{ project.name }}</div>

      <div class="doc-title" :title="activeDoc ? activeDoc.path : ''">
        <span v-if="dirty" class="dirty-dot" title="有未保存的修改">●</span>
        {{ activeDoc ? activeDoc.title : '未打开文件' }}
      </div>

      <el-button
        size="small"
        :loading="saving"
        :disabled="!activeDoc || activeDoc.kind !== 'flow' || !dirty"
        @click="saveDocument"
      >
        保存
      </el-button>

      <el-button
        size="small"
        type="primary"
        plain
        :loading="validating"
        :disabled="running || !activeDoc || activeDoc.kind !== 'flow' || projectDegraded"
        @click="doValidate"
      >
        校验
      </el-button>
      <el-button
        size="small"
        type="primary"
        :loading="running"
        :disabled="validating || !activeDoc || activeDoc.kind !== 'flow' || projectDegraded"
        @click="doRun"
      >
        运行
      </el-button>
      <el-button size="small" @click="envDrawerVisible = true">环境变量</el-button>
      <el-button
        size="small"
        :type="debugActive ? 'danger' : 'primary'"
        plain
        :loading="debugStarting"
        :disabled="running || validating || !activeDoc || activeDoc.kind !== 'flow' || projectDegraded"
        @click="toggleDebug"
      >
        {{ debugActive ? '结束调试' : '调试' }}
      </el-button>

      <el-button
        size="small"
        :loading="publishing"
        :disabled="!canPublish"
        :title="publishHint"
        @click="doPublish"
      >
        发布
      </el-button>

      <div class="spacer"></div>

      <el-button size="small" :disabled="!project || !project.launcher" @click="openLauncher">
        项目列表
      </el-button>
      <el-button size="small" :disabled="!project" @click="closeProject">关闭项目</el-button>

      <el-tag
        size="small"
        effect="plain"
        class="health"
        :type="serverOnline === null ? 'info' : serverOnline ? 'success' : 'danger'"
        @click="checkHealth"
      >
        {{ serverOnline === null ? '检测后端…' : serverOnline ? '后端在线' : '后端未连接' }}
      </el-tag>
    </header>

    <div
      v-if="publishInfo"
      class="publish-bar"
      :class="publishInfo.ok ? 'is-ok' : 'is-error'"
      role="status"
    >
      <span class="publish-text">{{ publishInfo.text }}</span>
      <el-button v-if="publishInfo.ok" size="small" plain @click="copyPublishUuid">
        复制 uuid
      </el-button>
      <button
        class="publish-close"
        type="button"
        aria-label="关闭发布提示"
        @click="publishInfo = null"
      >
        ×
      </button>
    </div>

    <div v-if="projectDegraded" class="project-degraded" role="alert">
      <div class="degraded-text">插件加载失败，校验/运行/调试不可用；可删除冲突插件后重启项目。</div>
      <div v-if="projectErrors.length" class="degraded-detail">{{ projectErrors.join('；') }}</div>
    </div>

    <main class="main">
      <ActivityBar v-model:active="leftView" />

      <template v-if="layout.leftOpen">
        <Palette
          v-if="leftView === 'components'"
          :plugins="plugins"
          :style="{ width: layout.leftWidth + 'px' }"
          @add="addNode"
          @collapse="togglePanel('left')"
        />
        <ProjectPanel
          v-else
          :project="project"
          :style="{ width: layout.leftWidth + 'px' }"
          @open="openDocument"
          @collapse="togglePanel('left')"
          @renamed="onPathRenamed"
          @deleted="onPathDeleted"
        />
        <div
          class="resize-handle resize-vertical"
          title="拖拽调整左栏宽度"
          @pointerdown="startResize('left', $event)"
        />
      </template>
      <CollapsedRail
        v-else
        side="left"
        :label="leftView === 'components' ? '组件库' : '资源管理器'"
        @expand="togglePanel('left')"
      />

      <div v-if="activeDoc && activeDoc.kind === 'flow'" class="canvas-host">
        <GraphCanvas
          ref="graphRef"
          v-model:nodes="nodes"
          :edges="canvasEdges"
          class="canvas"
          :node-types="nodeTypes"
          @connect="onConnect"
          @drop-component="addNode"
          @remove-edges="onEdgesRemoved"
          @selection-change="onSelectionChange"
          @node-drag-stop="onNodeDragStop"
          @copy="copySelection"
          @paste="pasteClipboard"
          @context-menu="onCanvasContextMenu"
        />
        <FileSyncBar
          class="canvas-sync"
          :changed="diskChanged"
          :missing="diskMissing"
          @reload="reloadFromDisk"
        />
      </div>
      <TextViewer v-else-if="activeDoc" :path="activeDoc.path" class="canvas" />
      <div v-else class="canvas empty-doc">
        <p>从左侧资源管理器打开一个 <code>.flow</code> 文件</p>
        <p class="muted small">右键目录可以新建流程图。</p>
      </div>
    </main>

    <div
      v-if="layout.bottomOpen"
      class="resize-handle resize-horizontal"
      title="拖拽调整底部高度"
      @pointerdown="startResize('bottom', $event)"
    />
    <BottomDock
      v-if="layout.bottomOpen"
      v-model:active-tab="activeTab"
      :report="validateReport"
      :run="runResult"
      :debug-active="debugActive"
      :debug-view="debugView"
      :debug-logs="debugLogs"
      :debug-error="debugError"
      :inspect="inspectNode"
      :style="{ height: layout.bottomHeight + 'px' }"
      @collapse="togglePanel('bottom')"
      @debug-continue="continueDebug"
      @debug-stop="stopDebugExecution"
    />
    <CollapsedRail
      v-else
      side="bottom"
      label="运行与调试"
      @expand="togglePanel('bottom')"
    />

    <EnvDrawer v-model:visible="envDrawerVisible" v-model:rows="workflowEnv" />

    <ContextMenu
      v-if="contextMenu"
      :key="contextMenu.id"
      :x="contextMenu.x"
      :y="contextMenu.y"
      :items="contextMenu.items"
      @select="onMenuSelect"
      @close="contextMenu = null"
    />
  </div>
</template>

<style scoped>
.app {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
}

.topbar {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 48px;
  flex: none;
  padding: 0 12px;
  background: var(--panel);
  border-bottom: 1px solid var(--border);
}

.topbar :deep(.el-button + .el-button) {
  margin-left: 0;
}

.project-degraded {
  flex: none;
  padding: 8px 12px;
  background: #fdf6ec;
  border-bottom: 1px solid #f5dab1;
  color: #b88230;
  font-size: 12px;
  line-height: 18px;
}

.publish-bar {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 12px;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
  line-height: 18px;
}

.publish-bar.is-ok {
  background: #f0f9eb;
  border-bottom-color: #c2e7b0;
  color: #529b2e;
}

.publish-bar.is-error {
  background: #fef0f0;
  border-bottom-color: #fbc4c4;
  color: #c45656;
}

.publish-text {
  min-width: 0;
  word-break: break-all;
  user-select: all;
}

.publish-close {
  flex: none;
  margin-left: auto;
  padding: 0 4px;
  border: none;
  background: transparent;
  color: inherit;
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
}

.degraded-text {
  font-weight: 600;
}

.degraded-detail {
  margin-top: 2px;
  color: #a06a1f;
  white-space: pre-wrap;
  word-break: break-word;
}

.brand {
  font-weight: 600;
  font-size: 14px;
  margin-right: 6px;
  white-space: nowrap;
}

.project-chip {
  flex: none;
  max-width: 160px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 2px 8px;
  border: 1px solid var(--border);
  border-radius: 4px;
  color: var(--text-2);
  font-size: 12px;
}

.doc-title {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
}

.dirty-dot {
  flex: none;
  color: var(--warning);
  font-size: 12px;
}

.empty-doc {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  color: var(--text-2);
  background: var(--bg);
}

.empty-doc p {
  margin: 0;
}

.empty-doc code {
  padding: 0 3px;
  border-radius: 3px;
  background: #eef1f6;
  font-family: Consolas, 'Courier New', monospace;
  font-size: 12px;
}

.spacer {
  flex: 1;
}

.health {
  cursor: pointer;
}

.main {
  display: flex;
  flex: 1;
  min-height: 0;
}

.canvas {
  flex: 1;
  min-width: 0;
}

/* 画布 + 磁盘改动提示条：提示条浮在画布顶部，不挤压 Vue Flow 的尺寸 */
.canvas-host {
  position: relative;
  display: flex;
  flex: 1;
  min-width: 0;
  min-height: 0;
}

.canvas-sync {
  position: absolute;
  top: 8px;
  left: 8px;
  right: 8px;
  z-index: 5;
  overflow: hidden;
  border-radius: 4px;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.08);
}

.resize-handle {
  flex: none;
  touch-action: none;
  background: transparent;
  transition: background 0.15s;
}

.resize-vertical {
  width: 5px;
  cursor: col-resize;
}

.resize-horizontal {
  height: 5px;
  cursor: row-resize;
}

.resize-vertical:hover,
.resize-horizontal:hover {
  background: #d9ecff;
}
</style>
