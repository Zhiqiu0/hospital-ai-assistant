/**
 * 病历章节"子行"底层操作（components/workbench/recordLineOps.ts）
 *
 * 2026-12-04 从 recordSectionWriter.ts / recordFieldState.ts 拆出（两者均已超
 * 250 行上限，本次修"修复文本带前缀/多行"bug 又要往里加逻辑，先拆再改）。
 * 搬入的 normalizeColon / writeLineInSection / restoreLineFromSnapshot 行为不变
 * （仅把两处重复的"定位章节区间"代码收成 findSectionRange 共用）；
 * snapshotLine 是从 snapshotFieldState 行级分支原样抽出的，供"连带子行"快照复用；
 * readLineInSection 为本次新增，供撤销时判断连带子行是否已被他人改过。
 * 对外 API 仍由 recordSectionWriter / recordFieldState re-export，调用方路径不变。
 */

/**
 * 字段级"写入前快照"——记录该字段在写入前的真实状态，供精准撤销用。
 *
 * 三种状态：
 *   - 'absent'      ：该字段对应的行 / 章节内容**不存在**（LLM 生成的精简版没生成）
 *   - 'placeholder' ：行 / 章节存在但内容是 "[未填写，需补充]"
 *   - 'value'       ：行 / 章节存在且有具体内容（医生之前手填的）
 *
 * 撤销语义：
 *   - 'absent'      → 删除该行 / 清空章节（恢复成"原本就没"）
 *   - 'placeholder' → 写回占位符（用户原本就看到占位符，撤销后还看到占位符）
 *   - 'value'       → 写回原值（用户手写过的内容不能丢）
 *
 * siblings（2026-12-04 新增）：本次写入因修复文本里带了"同章节其他子行"而被
 * 连带改写的那些行的快照（见 lineFixSplitter.ts），撤销时一并还原。
 */
export interface FieldSnapshot {
  state: 'absent' | 'placeholder' | 'value'
  /** state='value' 时存原内容；其他状态忽略 */
  value?: string
  /** 被连带改写的同章节子行快照；没有连带改写时不存在 */
  siblings?: SiblingLineSnapshot[]
}

/** 一条被连带改写的子行的快照 */
export interface SiblingLineSnapshot {
  /** 子行前缀（如 "西医诊断："），与主字段同章节 */
  prefix: string
  /** 该行写入前的三态快照 */
  snapshot: FieldSnapshot
  /** 本次写入后该行应有的整行文本——撤销时只有当前行仍是它才还原，防冲掉后来的修改 */
  writtenLine: string
}

export const PLACEHOLDER_TEXT = '[未填写，需补充]'

/**
 * 把字符串里的英文冒号统一成中文冒号，便于跨格式匹配。
 *
 * 解决场景：
 *   prompt 模板里写的是 "T:__℃"（英文冒号），但 LLM 实际输出可能是
 *   "T：36.5°C"（中文冒号）或两者混用。前缀匹配时归一化两端，
 *   保证 "T:"、"T："、"T :" 都能命中"T:"前缀。
 */
export function normalizeColon(s: string): string {
  return s.replace(/:/g, '：')
}

/** 找出正文里所有【章节】标题的位置，返回目标章节的 [起, 止) 区间；不存在返回 null。 */
function findSectionRange(
  content: string,
  sectionHeader: string
): { start: number; end: number } | null {
  const sectionPattern = /【[^】]+】/g
  const matches: Array<{ index: number; header: string }> = []
  let m: RegExpExecArray | null
  while ((m = sectionPattern.exec(content)) !== null) {
    matches.push({ index: m.index, header: m[0] })
  }
  const idx = matches.findIndex(s => s.header === sectionHeader)
  if (idx === -1) return null
  const end = idx + 1 < matches.length ? matches[idx + 1].index : content.length
  return { start: matches[idx].index, end }
}

/**
 * 在指定章节内"行级"替换/插入。
 *
 * 行为：
 *   - 章节存在 + 前缀行存在  → 按 mode 替换该行
 *       mode='value'      ：替换前缀后的内容（保留前缀）
 *       mode='whole_line' ：整行换成 fix_text（fix_text 自带前缀）
 *   - 章节存在 + 前缀行不存在 → 在章节末尾插入新行
 *   - 章节不存在               → 返回原 content（由调用方决定是否走章节级兜底）
 *   - 取消写入（fixText 为空） + 行存在 → 行内容回滚到 "[未填写，需补充]"
 *   - 取消写入 + 行不存在               → 不动
 */
export function writeLineInSection(
  content: string,
  sectionHeader: string,
  linePrefix: string,
  fixText: string,
  mode: 'value' | 'whole_line' = 'value'
): string {
  const trimmedFix = fixText.trim()

  // 章节不存在 → 治本（2026-05-19）：不再兜底追加新章节
  // 旧实现把"映射缺失/章节没渲染"的 fix 文本悄悄写到病历末尾创建错误章节，
  // 是治疗意见/中医诊断/舌脉反复 bug 的根因。现在返回原 content，
  // 由调用方（QCIssuePanel）检测到"没变化"弹提示。
  const range = findSectionRange(content, sectionHeader)
  if (!range) return content

  // 章节范围内做行级处理
  const { start: sectionStart, end: sectionEnd } = range
  const lines = content.slice(sectionStart, sectionEnd).split('\n')

  // 行匹配统一走"归一化冒号 + trim 后 startsWith"，兼容中英文冒号 + 行首空格
  const normPrefix = normalizeColon(linePrefix)
  // fix_text 为空时的回滚值是占位符
  const writeValue = trimmedFix || PLACEHOLDER_TEXT

  let replaced = false
  const newLines = lines.map(line => {
    if (normalizeColon(line.trim()).startsWith(normPrefix)) {
      replaced = true
      return mode === 'whole_line' ? writeValue : linePrefix + writeValue
    }
    return line
  })

  if (replaced) {
    return content.slice(0, sectionStart) + newLines.join('\n') + content.slice(sectionEnd)
  }

  // 没找到前缀行：取消写入则不动；否则在章节末尾插入新行
  if (!trimmedFix) return content

  // 移除章节末尾空行后插入新行
  while (newLines.length > 1 && !newLines[newLines.length - 1].trim()) {
    newLines.pop()
  }
  newLines.push(mode === 'whole_line' ? trimmedFix : linePrefix + writeValue)
  // 章节之间保留空行
  return (
    content.slice(0, sectionStart) +
    newLines.join('\n') +
    '\n' +
    content.slice(sectionEnd).trimStart()
  )
}

/**
 * 读取某个前缀行在正文里的写入前三态（原 snapshotFieldState 行级分支，逻辑零改动）。
 * 注意沿用原实现：在全文范围找第一条匹配行，而非只在章节内找。
 */
export function snapshotLine(
  content: string,
  prefix: string,
  mode: 'value' | 'whole_line' = 'value'
): FieldSnapshot {
  const normPrefix = normalizeColon(prefix)
  for (const line of content.split('\n')) {
    if (normalizeColon(line.trim()).startsWith(normPrefix)) {
      // 取出"前缀后的值部分"
      const afterPrefix = line
        .trim()
        .substring(line.trim().indexOf(prefix.replace(/[:：]/g, '')) + prefix.length)
        .trim()
      // mode='whole_line' 时整行就是值（如 "T:36.5℃ P:78..."）
      const value = mode === 'whole_line' ? line.trim() : afterPrefix
      if (!value || value === PLACEHOLDER_TEXT) {
        return { state: 'placeholder' }
      }
      return { state: 'value', value: line } // 存整行便于精确还原
    }
  }
  return { state: 'absent' }
}

/** 读取章节内某前缀行的当前整行文本（trim 后）；章节或行不存在返回 null。 */
export function readLineInSection(
  content: string,
  sectionHeader: string,
  linePrefix: string
): string | null {
  const range = findSectionRange(content, sectionHeader)
  if (!range) return null
  const normPrefix = normalizeColon(linePrefix)
  const line = content
    .slice(range.start, range.end)
    .split('\n')
    .find(l => normalizeColon(l.trim()).startsWith(normPrefix))
  return line === undefined ? null : line.trim()
}

/** 行级字段的快照还原（含"删除整行"分支）。 */
export function restoreLineFromSnapshot(
  content: string,
  sectionHeader: string,
  linePrefix: string,
  snapshot: FieldSnapshot,
  mode: 'value' | 'whole_line'
): string {
  const range = findSectionRange(content, sectionHeader)
  if (!range) return content // 章节都不在了，撤销也没意义

  const { start: sectionStart, end: sectionEnd } = range
  const lines = content.slice(sectionStart, sectionEnd).split('\n')
  const normPrefix = normalizeColon(linePrefix)

  // 找当前行
  const lineIdx = lines.findIndex(line => normalizeColon(line.trim()).startsWith(normPrefix))

  if (snapshot.state === 'absent') {
    // 删除该行（写入前根本没这行）
    if (lineIdx === -1) return content // 已经没了，nothing to do
    const newLines = lines.filter((_, i) => i !== lineIdx)
    return content.slice(0, sectionStart) + newLines.join('\n') + content.slice(sectionEnd)
  }

  // 'placeholder' 或 'value'：替换 / 插入该行
  const restoredLine =
    snapshot.state === 'value' && snapshot.value !== undefined
      ? snapshot.value
      : mode === 'whole_line'
        ? PLACEHOLDER_TEXT
        : `${linePrefix}${PLACEHOLDER_TEXT}`

  if (lineIdx !== -1) {
    const newLines = [...lines]
    newLines[lineIdx] = restoredLine
    return content.slice(0, sectionStart) + newLines.join('\n') + content.slice(sectionEnd)
  }
  // 该行不存在却要还原成 placeholder/value——通常不会走到（snapshot.state='absent' 才会缺行）
  // 防御性兜底：在章节末尾插入
  const newLines = [...lines]
  while (newLines.length > 1 && !newLines[newLines.length - 1].trim()) newLines.pop()
  newLines.push(restoredLine)
  return (
    content.slice(0, sectionStart) +
    newLines.join('\n') +
    '\n' +
    content.slice(sectionEnd).trimStart()
  )
}
