/** 资源管理器树的差异判定：纯函数，可被 Node 直接 import 测试（不依赖 DOM / Vue）。 */

/** 树里现有子条目（`{ kind, name }`）与 `/api/tree` 的新列表是否一致；签名只看 kind + name，顺序不算。 */
export function sameTreeChildren(prevEntries, nextEntries) {
  const signature = (entries) => entries
    .map((entry) => `${entry.kind}\t${entry.name}`)
    .sort()
    .join('\n')
  return signature(prevEntries) === signature(nextEntries)
}
