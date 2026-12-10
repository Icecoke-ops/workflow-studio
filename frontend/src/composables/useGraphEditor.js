import { computed, markRaw, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

import ComponentNode from '../components/ComponentNode.vue'
import GroupFrame from '../components/GroupFrame.vue'
import GroupNode from '../components/GroupNode.vue'
import { readAddition } from '../addition.js'
import { collectCopy, planPaste } from '../clipboard.js'
import { buildNodeData, missingNodeData, planImport } from '../importWorkflow.js'
import { buildWorkflow as modelBuildWorkflow } from '../model.js'
import {
  canGroup,
  commonParent,
  connectionAllowed,
  createGroup,
  dissolveGroup,
  dropEdgesForNodes,
  groupPositions,
  isComponentNode,
  memberLeaves,
  moveGroupLeaves,
  nextGroupId,
  nodeBoxes,
  pruneGroups,
  projectGraph,
  renameGroup,
  selectionBox,
  selectionUnits,
  serializeGroups,
  setCollapsed,
  unitBox,
} from '../groups.js'
import { envToRows } from '../workflow.js'

/**
 * 图模型：真实节点/边/组 + 投影到画布的三件套，以及节点构造、子图接线、
 * 右键菜单、复制粘贴和工作流 JSON。调试装饰由外部通过 setComponentDecorator 注入。
 */
export function useGraphEditor({ plugins, typeDescs, typeColors, graphRef, isFlowOpen = () => true }) {
  const nodes = ref([])
  const edges = ref([])
  const canvasEdges = ref([])
  const groups = ref([])
  const selectedIds = ref([])
  const clipboard = ref(null)
  const contextMenu = ref(null)

  const workflowName = ref('未命名工作流')
  const workflowEnv = ref([])
  const additionState = ref(null)
  // 缺失组件画不出来的连线：导入时记下，导出时两端还在就原样写回
  const preservedInputs = ref([])

  const nodeTypes = {
    comp: markRaw(ComponentNode),
    group: markRaw(GroupNode),
    frame: markRaw(GroupFrame),
  }

  const componentIndex = computed(() => {
    const index = new Map()
    for (const plugin of plugins.value) {
      for (const component of plugin.components) {
        index.set(`${plugin.name}.${component.name}`, component)
      }
    }
    return index
  })

  // ---- 节点构造 ----------------------------------------------------------

  function nextNodeId() {
    const used = new Set(nodes.value.map((node) => node.id))
    let index = nodes.value.length + 1
    while (used.has(`n${index}`)) index += 1
    return `n${index}`
  }

  function autoPosition() {
    const index = nodes.value.length
    return { x: 80 + (index % 3) * 340, y: 60 + Math.floor(index / 3) * 440 }
  }

  function addNode({ plugin, component, position }) {
    if (!isFlowOpen()) {
      ElMessage.warning('先打开一个流程图文件')
      return
    }
    const entry = componentIndex.value.get(`${plugin}.${component}`)
    if (!entry) {
      ElMessage.error(`组件不存在：${plugin}.${component}`)
      return
    }
    const node = {
      id: nextNodeId(),
      type: 'comp',
      position: position || autoPosition(),
      data: buildNodeData(entry, {}, { typeDescs: typeDescs.value, typeColors: typeColors.value }),
    }
    nodes.value = [...nodes.value, node]
    reproject()
  }

  function onConnect(connection) {
    // 新连线只校验「两端不是同一可见实体」+ 端口类型兼容，不按层级拒绝。
    // 跨子图边界的连线必须放行：折叠组的跨组边就是这样产生的。
    // 校验只作用于用户新拉的线；不能交给 Vue Flow 的 isValidConnection prop，
    // 那会对每一条模型边重审，导入/投影边会被误杀。
    const real = connectionAllowed(nodes.value, groups.value, connection)
    if (!real) return
    const kept = edges.value.filter(
      (edge) => !(edge.target === real.target && edge.targetHandle === real.targetHandle),
    )
    kept.push({
      id: `e-${real.target}-${real.targetHandle}`,
      type: 'workflow',
      ...real,
    })
    edges.value = kept
    reproject()
  }

  // ---- 子图接线 ----------------------------------------------------------

  // 组件节点上的额外装饰（调试状态）由外部注入；默认原样返回。
  let componentDecorator = (node) => node

  function setComponentDecorator(fn) {
    componentDecorator = typeof fn === 'function' ? fn : (node) => node
  }

  /** 状态 / phase / 在途标记变了就刷新画布节点上的装饰字段，不动图结构。 */
  function refreshComponentDecorations() {
    nodes.value = nodes.value.map((node) =>
      isComponentNode(node) ? componentDecorator(node) : node,
    )
  }

  function decorateNodes(projectedNodes) {
    return projectedNodes.map((node) => {
      if (node.type === 'group') {
        return {
          ...node,
          data: {
            ...node.data,
            onDeleteSubgraph: deleteSubgraph,
            onToggleCollapse: toggleGroupCollapsed,
            onRename: renameOne,
          },
        }
      }
      if (node.type === 'frame') {
        return {
          ...node,
          data: { ...node.data, onToggleCollapse: toggleGroupCollapsed, onRename: renameOne },
        }
      }
      return componentDecorator({ ...node, data: { ...node.data, onDelete: removeComponent } })
    })
  }

  function decorateEdges(projectedEdges) {
    return projectedEdges.map((edge) => ({
      ...edge,
      data: { onDelete: (id) => onEdgesRemoved([id]) },
    }))
  }

  /** 真实节点/边/组 -> 画布三件套：组件节点（折叠时 hidden）+ 组卡片/框 + 投影边。 */
  function reproject() {
    const projected = projectGraph({ nodes: nodes.value, edges: edges.value, groups: groups.value })
    nodes.value = decorateNodes(projected.nodes)
    canvasEdges.value = decorateEdges(projected.edges)
  }

  function removeComponent(id) {
    nodes.value = nodes.value.filter((node) => node.id !== id)
    edges.value = dropEdgesForNodes(edges.value, [id])
    groups.value = pruneGroups(groups.value, nodes.value)
    reproject()
  }

  function onEdgesRemoved(ids) {
    const removed = new Set(ids)
    const next = edges.value.filter((edge) => !removed.has(edge.id))
    if (next.length === edges.value.length) return
    edges.value = next
    reproject()
  }

  function onSelectionChange(ids) {
    selectedIds.value = ids
  }

  function groupSelection() {
    const units = selectionUnits(groups.value, selectedIds.value)
    const parent = commonParent(groups.value, units)
    if (units.length < 2 || parent === undefined) {
      ElMessage.warning('请先选中同一层的至少两个单元')
      return
    }
    const box = selectionBox(units, groups.value, nodeBoxes(nodes.value))
    groups.value = createGroup(groups.value, {
      id: nextGroupId(groups.value, nodes.value),
      title: `子图 ${groups.value.length + 1}`,
      units,
      parent,
      position: box ? { x: box.x + box.width / 2, y: box.y + box.height / 2 } : null,
    })
    reproject()
    graphRef.value?.clearSelection?.()
  }

  function dissolveOne(groupId) {
    groups.value = dissolveGroup(groups.value, groupId)
    reproject()
    graphRef.value?.clearSelection?.()
  }

  /** 删除整棵子图：叶子组件、相关边、该组和全部嵌套组一起删，父组交给 pruneGroups 收敛。 */
  async function deleteSubgraph(groupId) {
    const group = groups.value.find((item) => item.id === groupId)
    if (!group) return
    // 先按实际要删的集合取数：members 里有重复 id 时 leaf 条数会比去重后的节点数多
    const doomedNodes = new Set(memberLeaves(groups.value, groupId).map((leaf) => leaf.nodeId))
    try {
      await ElMessageBox.confirm(
        `将删除「${group.title}」及其中 ${doomedNodes.size} 个组件，无法撤销`,
        '删除子图',
        { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
    nodes.value = nodes.value.filter((node) => !doomedNodes.has(node.id))
    edges.value = dropEdgesForNodes(edges.value, [...doomedNodes])
    groups.value = pruneGroups(groups.value, nodes.value)
    reproject()
    // 子树随 prune 消失：选中集合里已不存在的节点/组 id 统一清掉（保留的是确定收敛，不赌 watch 时序）
    const alive = new Set(nodes.value.map((node) => node.id))
    selectedIds.value = selectedIds.value.filter((id) => alive.has(id))
  }

  function toggleGroupCollapsed(groupId, collapsed) {
    let position = null
    if (collapsed) {
      const box = unitBox(groupId, groups.value, nodeBoxes(nodes.value))
      if (box) position = { x: box.x + box.width / 2, y: box.y + box.height / 2 }
    }
    groups.value = setCollapsed(groups.value, groupId, collapsed, position)
    reproject()
  }

  function renameOne(groupId, title) {
    groups.value = renameGroup(groups.value, groupId, title)
    reproject()
  }

  /** 折叠组卡片拖动结束：卡片本身由画布挪，后代节点要按同一位移跟上，展开后才在原处。
   *  卡片位置有效时无条件写回模型——空组没有后代可平移，不写回的话下次 reproject 会弹回。 */
  function onNodeDragStop({ id, delta, position }) {
    const group = groups.value.find((item) => item.id === id)
    if (!group?.collapsed) return
    const hasPosition = position && Number.isFinite(position.x) && Number.isFinite(position.y)
    const moved = moveGroupLeaves(groups.value, id, nodes.value, delta)
    if (moved === nodes.value && !hasPosition) return
    nodes.value = hasPosition
      ? moved.map((node) =>
          node.id === id && node.type === 'group'
            ? { ...node, position: { x: position.x, y: position.y } }
            : node,
        )
      : moved
    reproject()
  }

  // ---- 右键菜单 ----------------------------------------------------------

  let menuSeq = 0

  /** 画布右键落点 -> 菜单项（每项自带动作，点击即执行）。 */
  function onCanvasContextMenu(payload) {
    if (!payload) {
      contextMenu.value = null
      return
    }
    const { x, y, nodeId } = payload
    const node = nodeId ? nodes.value.find((item) => item.id === nodeId) : null
    if (!node) {
      contextMenu.value = {
        id: ++menuSeq,
        x,
        y,
        items: [{ label: '粘贴', disabled: !clipboard.value, action: () => pasteClipboard() }],
      }
      return
    }

    // 右键未选中的单元 -> 先把它设成唯一选中；已在选中集合里 -> 保留多选（组合才够得着）
    const unit = selectionUnits(groups.value, [node.id])[0]
    const selectedUnits = selectionUnits(groups.value, selectedIds.value)
    const keepSelection = selectedUnits.includes(unit)
    if (!keepSelection) graphRef.value?.selectOnly?.([node.id])
    const units = keepSelection ? selectedUnits : [unit]
    const ids = keepSelection ? selectedIds.value : [node.id]

    const items = [{ label: '复制', action: () => copySelection(ids) }]
    if (!isComponentNode(node)) {
      items.push({ label: '解散子图', action: () => dissolveOne(unit) })
      items.push({ label: '删除子图', danger: true, action: () => deleteSubgraph(unit) })
    }
    if (canGroup(groups.value, units)) items.push({ label: '组合', action: () => groupSelection() })

    contextMenu.value = { id: ++menuSeq, x, y, items }
  }

  function onMenuSelect(item) {
    contextMenu.value = null
    item.action()
  }

  // ---- 复制 / 粘贴 --------------------------------------------------------

  function copySelection(ids = selectedIds.value) {
    const snapshot = collectCopy({
      nodes: nodes.value,
      edges: edges.value,
      groups: groups.value,
      selectedIds: ids,
    })
    if (!snapshot.nodes.length) {
      ElMessage.warning('请先选中要复制的节点或子图')
      return
    }
    clipboard.value = snapshot
  }

  function pasteClipboard() {
    if (!clipboard.value) return
    const plan = planPaste(clipboard.value, { nodes: nodes.value, groups: groups.value })
    const created = plan.nodes.map((item) => {
      const entry = componentIndex.value.get(`${item.plugin}.${item.component}`)
      return {
        id: item.id,
        type: 'comp',
        position: item.position,
        data: entry
          ? buildNodeData(entry, item.config, {
              typeDescs: typeDescs.value,
              typeColors: typeColors.value,
            })
          : missingNodeData(item.plugin, item.component, item.config),
      }
    })
    nodes.value = [...nodes.value, ...created]
    edges.value = [...edges.value, ...plan.edges]
    groups.value = [...groups.value, ...plan.groups]
    reproject()
  }

  // ---- 工作流 JSON -------------------------------------------------------

  function buildWorkflow() {
    return modelBuildWorkflow({
      name: workflowName.value,
      nodes: nodes.value,
      edges: edges.value,
      envRows: workflowEnv.value,
      addition: additionState.value,
      groups: serializeGroups(pruneGroups(groups.value, nodes.value), groupPositions(nodes.value)),
      preservedInputs: preservedInputs.value,
    })
  }

  // 内容签名只包含会写进文件的字段（节点位置在 addition 里）；选中、调试状态不进签名。
  const contentSignature = computed(() => JSON.stringify(buildWorkflow()))

  // 仍有多少节点是"组件没加载"的占位：保存时要说明这些节点的参数/连线按原样保留
  const missingCount = computed(
    () => nodes.value.filter((node) => node.data && node.data.missing).length,
  )

  function importEnv(raw) {
    if (raw.env === undefined) {
      workflowEnv.value = []
      return
    }
    const rows = envToRows(raw.env)
    if (rows === null) {
      workflowEnv.value = []
      ElMessage.warning('工作流顶层 env 不是对象，已忽略')
      return
    }
    workflowEnv.value = rows
  }

  /** 载入一份工作流 JSON 到画布；取景由 openDocument 在画布挂载后做。 */
  function applyWorkflow(raw) {
    const plan = planImport(raw, {
      componentFor: (plugin, component) => componentIndex.value.get(`${plugin}.${component}`),
      typeDescs: typeDescs.value,
      typeColors: typeColors.value,
    })
    const addition = readAddition(raw)

    workflowName.value = plan.name
    importEnv(raw)
    additionState.value = addition
    preservedInputs.value = plan.preservedInputs || []
    groups.value = plan.groups
    nodes.value = plan.nodes
    edges.value = plan.edges
    selectedIds.value = []
    reproject()

    if (addition.warning) {
      ElMessage.warning(addition.warning)
    }
    if (plan.droppedGroups) {
      ElMessage.warning(
        `导入时忽略 ${plan.droppedGroups} 个子图分组（id 为空、重复或与节点冲突）`,
      )
    }
    const prunedParts = []
    if (plan.prunedGroups) prunedParts.push(`丢弃 ${plan.prunedGroups} 组`)
    if (plan.trimmedMembers) prunedParts.push(`移除 ${plan.trimmedMembers} 个成员`)
    if (prunedParts.length) {
      ElMessage.warning(`导入时按文件里现有节点裁剪分组：${prunedParts.join('、')}`)
    }
    if (plan.missing.length) {
      ElMessage.warning(
        `有 ${plan.missing.length} 个组件未加载：${[...new Set(plan.missing)].join(', ')}`,
      )
    }
    if (plan.skipped.length) {
      ElMessage.warning(`导入时跳过 ${plan.skipped.length} 项：${plan.skipped.slice(0, 3).join('；')}`)
    }
  }

  function resetCanvas() {
    nodes.value = []
    edges.value = []
    canvasEdges.value = []
    groups.value = []
    selectedIds.value = []
    workflowName.value = '未命名工作流'
    workflowEnv.value = []
    additionState.value = null
    preservedInputs.value = []
  }

  return {
    nodes,
    edges,
    canvasEdges,
    groups,
    selectedIds,
    clipboard,
    contextMenu,
    workflowName,
    workflowEnv,
    additionState,
    preservedInputs,
    nodeTypes,
    componentIndex,
    addNode,
    onConnect,
    onEdgesRemoved,
    onSelectionChange,
    groupSelection,
    dissolveOne,
    deleteSubgraph,
    toggleGroupCollapsed,
    renameOne,
    onNodeDragStop,
    onCanvasContextMenu,
    onMenuSelect,
    copySelection,
    pasteClipboard,
    buildWorkflow,
    contentSignature,
    applyWorkflow,
    resetCanvas,
    missingCount,
    reproject,
    setComponentDecorator,
    refreshComponentDecorations,
  }
}
