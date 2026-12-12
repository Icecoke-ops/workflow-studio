import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'

import { ensureOk, payloadErrors, startDebugSession, stopDebugSession } from '../api.js'
import { DebugClient } from '../debug/client.js'
import { EMPTY_VIEW, appendLog, applyState, isBusy } from '../debug/model.js'

/**
 * 调试会话（协议见 docs/CONTRACT.md §9.6 / §6.1）：会话状态、报文处理、
 * 节点详情 inspect，以及给组件节点挂调试信息的 withDebug 装饰。
 */
export function useDebugSession({
  buildWorkflow,
  nodes,
  setComponentDecorator,
  refreshComponentDecorations,
  layout,
  saveLayout,
  activeTab,
}) {
  const debugSession = ref(null) // { session, port, token }
  const debugView = ref(EMPTY_VIEW)
  const debugLogs = ref([])
  const debugError = ref('')
  const debugStarting = ref(false)
  let debugClient = null

  const debugActive = computed(() => debugSession.value !== null)
  const debugBusy = computed(() => isBusy(debugView.value.phase))

  /** 组件节点挂调试信息：右上角运行三角 + 状态描边；非调试态一律 null。 */
  function withDebug(node) {
    const status = debugActive.value ? debugView.value.nodes[node.id]?.status || 'unrun' : null
    return {
      ...node,
      data: {
        ...node.data,
        debugStatus: status,
        debugCanRun: debugActive.value && !debugBusy.value,
        onDebugRun: runDebugNode,
      },
    }
  }

  function onDebugState(state) {
    debugView.value = applyState(debugView.value, state)
    refreshComponentDecorations()
  }

  function onDebugLog(message) {
    debugLogs.value = appendLog(debugLogs.value, message)
  }

  function onDebugError(message) {
    debugError.value = typeof message?.message === 'string' ? message.message : '调试出错'
  }

  // inspect 详情：一次只挂一条，回包按节点 id 对上才 resolve；20 秒没回就 reject
  let inspectPending = null

  // 唯一结算点：摘 pending、清定时器，再 resolve/reject
  function finishInspect(error, data) {
    const pending = inspectPending
    if (!pending) return
    inspectPending = null
    clearTimeout(pending.timer)
    if (error) pending.reject(error)
    else pending.resolve(data)
  }

  function onDebugInspect(data) {
    if (data?.node === inspectPending?.id) finishInspect(null, data)
  }

  function inspectNode(id) {
    if (!debugClient) return Promise.reject(new Error('调试连接已断开'))
    return new Promise((resolve, reject) => {
      finishInspect(new Error('已发起新的详情请求'))
      const timer = setTimeout(() => finishInspect(new Error('没拿到详情')), 20000)
      inspectPending = { id, timer, resolve, reject }
      if (!debugClient.send({ cmd: 'inspect', id })) finishInspect(new Error('调试连接已断开'))
    })
  }

  function onDebugClose() {
    if (!debugActive.value) return
    finishInspect(new Error('调试进程已退出'))
    ElMessage.warning('调试进程已退出')
    void stopDebug()
  }

  async function startDebug() {
    if (debugStarting.value || debugActive.value) return
    debugStarting.value = true
    let started = null
    try {
      started = await startDebugSession(buildWorkflow())
      // Studio 启动失败是 200 + ok:false，errors 里带原因和子进程 stderr 尾部，原样透给用户
      const incomplete = '调试服务返回的会话信息不完整'
      ensureOk(started, incomplete)
      if (!started?.session || !started?.port || !started?.token) {
        throw new Error(payloadErrors(started, incomplete))
      }
      const client = new DebugClient({
        port: started.port,
        token: started.token,
        handlers: {
          onState: onDebugState,
          onLog: onDebugLog,
          onError: onDebugError,
          onInspect: onDebugInspect,
          onClose: onDebugClose,
        },
      })
      debugClient = client
      await client.connect()
      debugSession.value = started
      debugView.value = EMPTY_VIEW
      debugLogs.value = []
      debugError.value = ''
      refreshComponentDecorations()
      // 调试面板就在底部 dock 里：展开并切到调试页签
      layout.value.bottomOpen = true
      activeTab.value = 'debug'
      saveLayout()
      client.send({ cmd: 'state' })
    } catch (err) {
      debugClient?.close()
      debugClient = null
      debugSession.value = null
      debugView.value = EMPTY_VIEW
      refreshComponentDecorations()
      if (started?.session) {
        await stopDebugSession(started.session).catch(() => {})
      }
      ElMessage.error(`启动调试失败：${err.message}`)
    } finally {
      debugStarting.value = false
    }
  }

  async function stopDebug() {
    const info = debugSession.value
    finishInspect(new Error('调试连接已断开'))
    debugClient?.close()
    debugClient = null
    debugSession.value = null
    debugView.value = EMPTY_VIEW
    debugLogs.value = []
    debugError.value = ''
    refreshComponentDecorations()
    // 停在调试页签时退回运行结果；在别的页签就不打扰。放在 await 之前，避免收子进程期间用户切页签被覆盖
    if (activeTab.value === 'debug') activeTab.value = 'run'
    if (info?.session) {
      try {
        await stopDebugSession(info.session)
      } catch {
        // 子进程可能已经自己退了
      }
    }
  }

  async function toggleDebug() {
    if (debugStarting.value) return
    if (debugActive.value) await stopDebug()
    else await startDebug()
  }

  function sendDebugCommand(cmd) {
    if (!debugClient || debugBusy.value) return
    debugError.value = ''
    if (!debugClient.send(cmd)) {
      ElMessage.warning('调试连接已断开')
    }
  }

  function runDebugNode(nodeId) {
    const node = nodes.value.find((item) => item.id === nodeId)
    if (!node) return
    sendDebugCommand({ cmd: 'run_node', id: nodeId, config: node.data.config || {} })
  }

  function continueDebug() {
    sendDebugCommand({ cmd: 'continue' })
  }

  function stopDebugExecution() {
    debugClient?.send({ cmd: 'stop' })
  }

  // 调试装饰注入图模型：状态变化时由本模块主动触发重挂
  setComponentDecorator(withDebug)

  return {
    debugSession,
    debugView,
    debugLogs,
    debugError,
    debugStarting,
    debugActive,
    debugBusy,
    inspectNode,
    startDebug,
    stopDebug,
    toggleDebug,
    sendDebugCommand,
    runDebugNode,
    continueDebug,
    stopDebugExecution,
    withDebug,
  }
}
