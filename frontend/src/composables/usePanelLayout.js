import { ref } from 'vue'

import { trackPointer } from '../pointer.js'

/** 三面板布局（左栏 / 底部 dock）：开合与尺寸，localStorage 持久化。 */

const LAYOUT_KEY = 'workflow-studio:layout'

export function usePanelLayout() {
  const layout = ref({
    leftOpen: true,
    bottomOpen: true,
    leftWidth: 248,
    bottomHeight: 232,
  })

  function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value))
  }

  function clampNumber(value, fallback, min, max) {
    const number = Number(value)
    return Number.isFinite(number) ? clamp(number, min, max) : fallback
  }

  function loadLayout() {
    try {
      const saved = JSON.parse(localStorage.getItem(LAYOUT_KEY) || 'null')
      if (!saved || typeof saved !== 'object') return
      for (const key of ['leftOpen', 'bottomOpen']) {
        if (typeof saved[key] === 'boolean') layout.value[key] = saved[key]
      }
      layout.value.leftWidth = clampNumber(saved.leftWidth, 248, 180, 420)
      layout.value.bottomHeight = clampNumber(saved.bottomHeight, 232, 120, 600)
    } catch {
      // localStorage 不可用时用默认布局
    }
  }

  function saveLayout() {
    try {
      localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout.value))
    } catch {
      // 忽略隐私模式等写入失败
    }
  }

  function togglePanel(panel) {
    if (panel === 'left') layout.value.leftOpen = !layout.value.leftOpen
    else layout.value.bottomOpen = !layout.value.bottomOpen
    saveLayout()
  }

  function startResize(panel, event) {
    if (event.button !== 0) return
    event.preventDefault()
    const startX = event.clientX
    const startY = event.clientY
    const startWidth = layout.value.leftWidth
    const startHeight = layout.value.bottomHeight

    const onMove = (moveEvent) => {
      if (panel === 'left') {
        layout.value.leftWidth = clamp(startWidth + (moveEvent.clientX - startX), 180, 420)
      } else {
        layout.value.bottomHeight = clamp(startHeight - (moveEvent.clientY - startY), 120, 600)
      }
    }

    trackPointer(onMove, saveLayout)
  }

  loadLayout()

  return { layout, saveLayout, togglePanel, startResize }
}
