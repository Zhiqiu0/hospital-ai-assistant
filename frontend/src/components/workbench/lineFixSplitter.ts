/**
 * 行级修复文本规范化：去重复前缀 + 拆出同章节其他子行（components/workbench/lineFixSplitter.ts）
 *
 * 2026-12-04 生产实测复现两次的 bug：医生在质控卡片的修复框里很自然地"连前缀一起写、
 * 甚至写多行"，例如在「中医诊断」卡片里写
 *     中医诊断：感冒 — 风寒束表证
 *     西医诊断：急性上呼吸道感染
 * 旧逻辑把整段当作"中医诊断："后面的值原样塞进去，得到
 * 「中医诊断：中医诊断：感冒…」+ 多出一行西医诊断，原「西医诊断：偏头痛」残留
 * → 正文格式错乱，后端回写 HIS 拆不开字段只能降级发全文、诊断编码丢失。
 *
 * 规范化规则（只作用于 value 模式、前缀以冒号结尾的子行字段）：
 *   1. 任一行以**本字段前缀**开头（全/半角冒号均可）→ 去掉这个重复前缀，余下归本字段
 *   2. 任一行以**同一章节其他已知子行前缀**开头 → 拆出来写到那一子行（替换其值）
 *   3. 其余行（不认识的）原样保留为本字段值的一部分，按原顺序拼接——不误拆医生的多行内容
 *   4. 拆出的值为空（如只写了"治则治法："）→ 忽略，不把那一行清成占位符
 * 只认同章节前缀，因此内容绝不会被写进不相关章节。
 */
import { FIELD_TO_LINE_PREFIX } from './qcFieldConstants'
import {
  normalizeColon,
  readLineInSection,
  restoreLineFromSnapshot,
  snapshotLine,
  writeLineInSection,
  type SiblingLineSnapshot,
} from './recordLineOps'

type LineConfig = (typeof FIELD_TO_LINE_PREFIX)[string]

/** 拆分结果：own=本字段的值；siblings=要连带写入的同章节子行 */
export interface SplitLineFix {
  own: string
  siblings: Array<{ prefix: string; value: string }>
}

/**
 * 是否参与规范化：只有 value 模式且前缀以冒号结尾的子行。
 * 排除 whole_line（生命体征整行自带 T:/P: 等多个标记）与专项评估这类不以冒号
 * 收尾的前缀（"· 疼痛评估" 后面还跟"（NRS评分）："等变体，按冒号切分不可靠）。
 */
function isNormalizable(cfg: LineConfig): boolean {
  return (cfg.mode ?? 'value') === 'value' && /[:：]$/.test(cfg.prefix)
}

/** 同章节内除本字段外的其他可规范化子行前缀（按前缀去重：中英文键会指向同一前缀） */
function siblingPrefixesOf(cfg: LineConfig): string[] {
  const own = normalizeColon(cfg.prefix)
  const seen = new Set<string>()
  const result: string[] = []
  for (const other of Object.values(FIELD_TO_LINE_PREFIX)) {
    const norm = normalizeColon(other.prefix)
    if (other.section !== cfg.section || !isNormalizable(other) || norm === own) continue
    if (seen.has(norm)) continue
    seen.add(norm)
    result.push(other.prefix)
  }
  return result
}

/**
 * 行若以 prefix 开头（忽略行首空白、冒号全半角归一），返回去掉前缀后的值（已 trim）；
 * 否则返回 null。normalizeColon 是等长替换，所以可以直接按 prefix.length 切原文。
 */
function stripPrefix(line: string, prefix: string): string | null {
  const t = line.trim()
  if (!normalizeColon(t).startsWith(normalizeColon(prefix))) return null
  return t.slice(prefix.length).trim()
}

/**
 * 按上述规则拆分修复文本。字段不是"可规范化的行级字段"时返回 null（调用方走原逻辑）。
 * 对不含任何前缀行的普通文本，own 与原 fixText.trim() 等价（仅 \r\n 统一成 \n），
 * 因此对既有调用（含批量补全 useRecordSupplement）行为不变。
 */
export function splitLineFixText(fieldName: string, fixText: string): SplitLineFix | null {
  const cfg = FIELD_TO_LINE_PREFIX[fieldName]
  if (!cfg || !isNormalizable(cfg)) return null
  const siblingPrefixes = siblingPrefixesOf(cfg)
  const ownParts: string[] = []
  // 用 Map 保持子行首次出现的顺序；同一子行出现多次则按顺序换行拼接，不丢内容
  const siblingValues = new Map<string, string[]>()

  for (const raw of fixText.split(/\r?\n/)) {
    // 规则 1：本字段重复前缀 → 去前缀
    const ownValue = stripPrefix(raw, cfg.prefix)
    if (ownValue !== null) {
      if (ownValue) ownParts.push(ownValue)
      continue
    }
    // 规则 2：同章节其他子行 → 拆出
    const sibling = siblingPrefixes.find(p => stripPrefix(raw, p) !== null)
    if (sibling) {
      const value = stripPrefix(raw, sibling) as string
      // 规则 4：空值忽略
      if (value) siblingValues.set(sibling, [...(siblingValues.get(sibling) ?? []), value])
      continue
    }
    // 规则 3：不认识的行原样归本字段
    ownParts.push(raw)
  }

  return {
    own: ownParts.join('\n').trim(),
    siblings: Array.from(siblingValues, ([prefix, values]) => ({
      prefix,
      value: values.join('\n'),
    })),
  }
}

/**
 * 行级字段写入入口（替代原先直接调 writeLineInSection）：先规范化再写。
 * 先写本字段，再按出现顺序写连带子行；子行不存在时沿用 writeLineInSection 的
 * "章节末尾插入"逻辑。本字段拆完为空但有连带子行时，不动本字段行——
 * 否则空值会被 writeLineInSection 当作"取消写入"回滚成占位符，吞掉医生已有内容。
 */
export function writeLineField(content: string, fieldName: string, fixText: string): string {
  const cfg = FIELD_TO_LINE_PREFIX[fieldName]
  const split = splitLineFixText(fieldName, fixText)
  if (!split) {
    return writeLineInSection(content, cfg.section, cfg.prefix, fixText, cfg.mode || 'value')
  }
  let next =
    split.own || split.siblings.length === 0
      ? writeLineInSection(content, cfg.section, cfg.prefix, split.own, 'value')
      : content
  for (const s of split.siblings) {
    next = writeLineInSection(next, cfg.section, s.prefix, s.value, 'value')
  }
  return next
}

/**
 * 写入前给"会被连带改写的子行"拍快照（供撤销用）。不涉及连带子行时返回空数组。
 * writtenLine 记下写入后该行的首行文本，撤销时用来判断这一行是否已被别人改过。
 */
export function snapshotSiblingLines(
  content: string,
  fieldName: string,
  fixText: string
): SiblingLineSnapshot[] {
  const split = splitLineFixText(fieldName, fixText)
  if (!split) return []
  return split.siblings.map(s => ({
    prefix: s.prefix,
    snapshot: snapshotLine(content, s.prefix),
    writtenLine: (s.prefix + s.value).split('\n')[0].trim(),
  }))
}

/**
 * 撤销时还原连带改写的子行（逆序还原，与写入顺序对称）。
 * 安全闸：只有当前行**仍是本次写入的结果**才还原；若医生之后手改过、或别的质控卡片
 * 又写过这一行，就保留现状——宁可少撤一行，也不冲掉后来的修改（per-field 撤销的
 * 一贯原则：交错操作时撤销一条不能影响其他条）。
 */
export function restoreSiblingLines(
  content: string,
  fieldName: string,
  siblings: SiblingLineSnapshot[]
): string {
  const cfg = FIELD_TO_LINE_PREFIX[fieldName]
  if (!cfg) return content
  let next = content
  for (const s of [...siblings].reverse()) {
    const current = readLineInSection(next, cfg.section, s.prefix)
    if (current === null || normalizeColon(current) !== normalizeColon(s.writtenLine)) continue
    next = restoreLineFromSnapshot(next, cfg.section, s.prefix, s.snapshot, 'value')
  }
  return next
}
