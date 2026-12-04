/**
 * 病历字段状态：写入前快照 / 精准撤销 / 光标定位（components/workbench/recordFieldState.ts）
 *
 * 2026-06-11 从 qcFieldMaps.ts 拆出，内容零改动。
 * 依赖 recordSectionWriter 的写入函数做撤销回写。
 * 2026-12-04：行级快照/还原底层搬到 recordLineOps.ts（本文件超 250 行上限）；
 * 新增"连带子行"快照——修复文本里带了同章节其他子行时一并记录、撤销时一并还原。
 */
import { restoreSiblingLines, snapshotSiblingLines } from './lineFixSplitter'
import { FIELD_TO_SECTION, FIELD_TO_LINE_PREFIX } from './qcFieldConstants'
import { FIELD_NAME_LABEL } from './qcFieldMeta'
import {
  normalizeColon,
  PLACEHOLDER_TEXT,
  restoreLineFromSnapshot,
  snapshotLine,
  type FieldSnapshot,
} from './recordLineOps'
import { writeSectionToRecord } from './recordSectionWriter'

// FieldSnapshot 类型定义（三态语义 + siblings 连带子行）见 recordLineOps.ts，
// 这里 re-export 维持 qcFieldMaps 桶文件既有导出不变
export type { FieldSnapshot } from './recordLineOps'

/**
 * 读取指定字段在病历里的当前状态——给"写入前快照"用。
 *
 * 行级字段（FIELD_TO_LINE_PREFIX）：找前缀匹配的行
 * 章节级字段（FIELD_TO_SECTION）：找对应章节的内容
 *
 * fixText（2026-12-04 新增，可选）：即将写入的修复文本。传入时若其中含同章节
 * 其他子行（如中医诊断框里写了"西医诊断：…"），会把这些被连带改写的行也拍下快照，
 * 存进 snapshot.siblings，让一次写入改了多行时撤销也能全部还原。
 */
export function snapshotFieldState(
  content: string,
  fieldName: string,
  fixText?: string
): FieldSnapshot {
  // 行级字段
  const lineConfig = FIELD_TO_LINE_PREFIX[fieldName]
  if (lineConfig) {
    const own = snapshotLine(content, lineConfig.prefix, lineConfig.mode || 'value')
    const siblings = fixText ? snapshotSiblingLines(content, fieldName, fixText) : []
    return siblings.length > 0 ? { ...own, siblings } : own
  }

  // 章节级字段
  const mapped = FIELD_TO_SECTION[fieldName]
  if (mapped === undefined || mapped === '') {
    return { state: 'absent' } // 全文类 / 未映射，撤销时不做特殊处理
  }
  const sectionPattern = /【[^】]+】/g
  const matches: Array<{ index: number; header: string }> = []
  let m: RegExpExecArray | null
  while ((m = sectionPattern.exec(content)) !== null) {
    matches.push({ index: m.index, header: m[0] })
  }
  const idx = matches.findIndex(s => s.header === mapped)
  if (idx === -1) return { state: 'absent' }
  const start = matches[idx].index + matches[idx].header.length
  const end = idx + 1 < matches.length ? matches[idx + 1].index : content.length
  const body = content.slice(start, end).trim()
  if (!body || body === PLACEHOLDER_TEXT) return { state: 'placeholder' }
  return { state: 'value', value: body }
}

/**
 * 按字段快照还原内容——撤销 QC 写入时调用。
 *
 * 行级字段（FIELD_TO_LINE_PREFIX）：
 *   - 'absent'      → 删除该行
 *   - 'placeholder' → 行内容置为占位符
 *   - 'value'       → 把原行写回（含前缀）
 *   - 另有 siblings → 被连带改写的子行逐一还原（仅当该行仍是本次写入结果时）
 *
 * 章节级字段：
 *   - 'absent'      → 章节内容清空（保留 header）
 *   - 'placeholder' → 章节内容置为占位符
 *   - 'value'       → 章节内容写回原值
 */
export function restoreFieldState(
  content: string,
  fieldName: string,
  snapshot: FieldSnapshot
): string {
  const lineConfig = FIELD_TO_LINE_PREFIX[fieldName]
  if (lineConfig) {
    const restored = restoreLineFromSnapshot(
      content,
      lineConfig.section,
      lineConfig.prefix,
      snapshot,
      lineConfig.mode || 'value'
    )
    // 连带子行：写入时是"先本字段后子行"，撤销时本字段已还原，再逆序还原子行
    return snapshot.siblings
      ? restoreSiblingLines(restored, fieldName, snapshot.siblings)
      : restored
  }
  // 章节级：用 writeSectionToRecord 逻辑回滚
  if (snapshot.state === 'value' && snapshot.value !== undefined) {
    return writeSectionToRecord(content, fieldName, snapshot.value)
  }
  // absent / placeholder 都用空串走 writeSectionToRecord，效果是清空章节内容（保留 header）
  return writeSectionToRecord(content, fieldName, '')
}

/**
 * 定位字段在病历正文中的字符位置（用于 AI 写入字段池的 chip 跳转）
 *
 * 行级字段 → 找该行 prefix 在 content 中的 index
 * 章节级字段 → 找 section header 的 index
 * 未映射字段 → 返回 null
 *
 * Returns:
 *   { start, end }：选区起止字符 index，调用方用 textarea.setSelectionRange
 *                    + textarea.focus 把光标定位到该行。
 *   null：找不到（字段未映射 / prefix 不在 content 里）。
 */
export function locateFieldInRecord(
  content: string,
  fieldName: string
): { start: number; end: number } | null {
  // 1. 行级：找 prefix
  const lineConfig = FIELD_TO_LINE_PREFIX[fieldName]
  if (lineConfig) {
    // 先把冒号归一化（content 和 prefix 可能用中/英文冒号）
    const normalizedContent = normalizeColon(content)
    const normalizedPrefix = normalizeColon(lineConfig.prefix)
    const idx = normalizedContent.indexOf(normalizedPrefix)
    if (idx >= 0) {
      // 找该行结束位置（下一个换行）
      const lineEnd = normalizedContent.indexOf('\n', idx)
      return {
        start: idx,
        end: lineEnd === -1 ? content.length : lineEnd,
      }
    }
    // prefix 找不到 → 退回 section header 兜底
    if (lineConfig.section) {
      const sectionIdx = content.indexOf(lineConfig.section)
      if (sectionIdx >= 0) {
        return { start: sectionIdx, end: sectionIdx + lineConfig.section.length }
      }
    }
    return null
  }

  // 2. 章节级：找 section header
  const mapped = FIELD_TO_SECTION[fieldName]
  if (mapped) {
    const idx = content.indexOf(mapped)
    if (idx >= 0) {
      return { start: idx, end: idx + mapped.length }
    }
  }

  // 3. fallback：尝试 fieldName 本身作 header
  const fallbackHeader = `【${FIELD_NAME_LABEL[fieldName] || fieldName}】`
  const idx = content.indexOf(fallbackHeader)
  if (idx >= 0) {
    return { start: idx, end: idx + fallbackHeader.length }
  }
  return null
}

/**
 * 提取字段当前内容摘要（2026-08-22 签发确认弹窗增强）
 *
 * 签发前"还有 N 处 AI 补全未确认"弹窗此前只列字段名，医生要确认内容
 * 仍得关弹窗回正文找。摘要直接取**实时正文**里该字段当前的内容——
 * 未确认字段必然未被医生编辑过（编辑即从池中移除），所以实时内容
 * 就是 AI 写入的内容，比写入时另存快照更准也更省状态。
 *
 * 行级字段 → 该行去掉"前缀："后的值；章节级 → 标题后首个非空行。
 * 超长截断加省略号；定位失败返回 null（弹窗退回只显示字段名）。
 */
export function extractFieldPreview(
  content: string,
  fieldName: string,
  maxLen = 60
): string | null {
  const loc = locateFieldInRecord(content, fieldName)
  if (!loc) return null
  let text = content.slice(loc.start, loc.end).trim()
  // 章节级/兜底定位只覆盖标题（如"【处理】"）——摘要要看到正文，向后取首个非空行
  if (/^【[^】]+】$/.test(text)) {
    const after = content.slice(loc.end).replace(/^\n+/, '')
    const nextBreak = after.indexOf('\n')
    text = (nextBreak === -1 ? after : after.slice(0, nextBreak)).trim()
  } else {
    // 行级定位覆盖整行（"舌象：舌红苔黄"）——去掉前缀只留值，字段名弹窗里已单独展示
    const colonIdx = normalizeColon(text).indexOf('：')
    if (colonIdx >= 0) text = text.slice(colonIdx + 1).trim()
  }
  if (!text) return null
  // 按码点切片（2026-08-28 极端字符审计）：String.slice 按 UTF-16 单元切，
  // 第 maxLen 位恰是生僻字（如 𨭉）前半个代理对时尾部显示乱码 �
  const chars = Array.from(text)
  return chars.length > maxLen ? `${chars.slice(0, maxLen).join('')}…` : text
}
