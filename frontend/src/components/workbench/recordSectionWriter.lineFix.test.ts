/**
 * 行级写入"修复文本规范化"回归测试（2026-12-04）
 *
 * 生产实测复现两次：医生在质控卡片修复框里连前缀一起写、甚至写多行
 * （「中医诊断：…\n西医诊断：…」「治则治法：…\n处理意见：…」），旧逻辑整段塞进
 * 当前字段，产生「中医诊断：中医诊断：…」+ 重复的西医诊断行，HIS 回写拆不开字段。
 * 本文件逐字比对：去重复前缀、拆出同章节子行、不认识的行保留、撤销全部还原。
 */
import { describe, expect, test } from 'vitest'
import { restoreFieldState, snapshotFieldState, writeSectionToRecord } from './qcFieldMaps'

/** 门诊病历样本：【诊断】与【治疗意见及措施】两个合并章节都带子行 */
const RECORD = `【主诉】
头痛3天

【诊断】
中医诊断：头痛 — 风邪上扰证
西医诊断：偏头痛

【治疗意见及措施】
治则治法：[未填写，需补充]
处理意见：[未填写，需补充]
复诊建议：3天后复诊
注意事项：[未填写，需补充]`

/** 模拟 QCIssuePanel 的写入 + 撤销流程：写入前快照（带 fix）→ 写入 → 按快照还原 */
function writeThenUndo(content: string, field: string, fix: string) {
  const snap = snapshotFieldState(content, field, fix)
  const written = writeSectionToRecord(content, field, fix)
  return { snap, written, restored: restoreFieldState(written, field, snap) }
}

describe('行级写入修复文本规范化 — 生产复现用例', () => {
  test('复现 1：中医诊断框里连写两行诊断 → 各归各行，不重复前缀、不残留旧西医诊断', () => {
    const fix = '中医诊断：感冒 — 风寒束表证\n西医诊断：急性上呼吸道感染'
    expect(writeSectionToRecord(RECORD, '中医诊断', fix)).toBe(`【主诉】
头痛3天

【诊断】
中医诊断：感冒 — 风寒束表证
西医诊断：急性上呼吸道感染

【治疗意见及措施】
治则治法：[未填写，需补充]
处理意见：[未填写，需补充]
复诊建议：3天后复诊
注意事项：[未填写，需补充]`)
  })

  test('复现 2：处理意见框里连写治则治法 → 治则治法写到自己那行，处理意见只留自身值', () => {
    const fix = '治则治法：疏风散寒\n处理意见：联调测试，无实际处置'
    expect(writeSectionToRecord(RECORD, '处理意见', fix)).toBe(`【主诉】
头痛3天

【诊断】
中医诊断：头痛 — 风邪上扰证
西医诊断：偏头痛

【治疗意见及措施】
治则治法：疏风散寒
处理意见：联调测试，无实际处置
复诊建议：3天后复诊
注意事项：[未填写，需补充]`)
  })

  test('英文键 treatment_plan 与中文键"处理意见"行为一致', () => {
    const fix = '治则治法：疏风散寒\n处理意见：联调测试，无实际处置'
    expect(writeSectionToRecord(RECORD, 'treatment_plan', fix)).toBe(
      writeSectionToRecord(RECORD, '处理意见', fix)
    )
  })
})

describe('行级写入修复文本规范化 — 边界规则', () => {
  test('半角冒号前缀同样识别（自身前缀去重 + 子行拆分）', () => {
    const fix = '中医诊断:感冒 — 风寒束表证\n西医诊断:急性上呼吸道感染'
    expect(writeSectionToRecord(RECORD, '中医诊断', fix)).toBe(
      writeSectionToRecord(
        RECORD,
        '中医诊断',
        '中医诊断：感冒 — 风寒束表证\n西医诊断：急性上呼吸道感染'
      )
    )
  })

  test('只带自身前缀的单行 → 去掉重复前缀', () => {
    const out = writeSectionToRecord(RECORD, '处理意见', '处理意见：口服布洛芬')
    expect(out).toContain('\n处理意见：口服布洛芬\n')
    expect(out).not.toContain('处理意见：处理意见')
  })

  test('不认识的行保留为当前字段值的一部分（不误拆医生的多行内容）', () => {
    const fix = '处理意见：口服布洛芬\n多饮水，注意休息'
    expect(writeSectionToRecord(RECORD, '处理意见', fix)).toContain(
      '处理意见：口服布洛芬\n多饮水，注意休息\n复诊建议：3天后复诊'
    )
  })

  test('其他章节的子行前缀不认（望诊属【体格检查】），按普通内容留在本字段', () => {
    const out = writeSectionToRecord(RECORD, '处理意见', '望诊：神清')
    expect(out).toContain('处理意见：望诊：神清')
    expect(out).not.toContain('【体格检查】')
  })

  test('只写了同章节其他子行 → 只改那一行，本字段保持原样（不被回滚成占位符）', () => {
    const base = RECORD.replace('处理意见：[未填写，需补充]', '处理意见：口服布洛芬')
    const out = writeSectionToRecord(base, '处理意见', '治则治法：疏风散寒')
    expect(out).toBe(base.replace('治则治法：[未填写，需补充]', '治则治法：疏风散寒'))
  })

  test('连带子行原本不存在 → 插入到本章节末尾，不跑到其他章节', () => {
    const base = RECORD.replace('\n注意事项：[未填写，需补充]', '')
    const out = writeSectionToRecord(base, '处理意见', '处理意见：口服布洛芬\n注意事项：忌辛辣')
    expect(out.endsWith('复诊建议：3天后复诊\n注意事项：忌辛辣\n')).toBe(true)
    expect(out).toContain('处理意见：口服布洛芬\n')
  })

  test('拆出的子行值为空（只写了"治则治法："）→ 忽略，不清空那一行', () => {
    const base = RECORD.replace('治则治法：[未填写，需补充]', '治则治法：疏风散寒')
    const out = writeSectionToRecord(base, '处理意见', '治则治法：\n口服布洛芬')
    expect(out).toContain('治则治法：疏风散寒\n处理意见：口服布洛芬\n')
  })

  test('不带任何前缀的普通文本行为不变（批量补全 useRecordSupplement 的常规输入）', () => {
    expect(writeSectionToRecord(RECORD, '处理意见', '口服布洛芬')).toBe(
      RECORD.replace('处理意见：[未填写，需补充]', '处理意见：口服布洛芬')
    )
  })

  test('生命体征 whole_line 字段不参与规范化（整行自带 T:/P: 标记）', () => {
    const rec = '【体格检查】\nT:36.5℃\n望诊：神清'
    expect(writeSectionToRecord(rec, 'physical_exam_vitals', 'T:37℃ P:80次/分')).toBe(
      '【体格检查】\nT:37℃ P:80次/分\n望诊：神清'
    )
  })
})

describe('行级写入修复文本规范化 — 撤销还原', () => {
  test('复现 1 撤销：中医诊断 + 连带改写的西医诊断全部还原（逐字等于原文）', () => {
    const fix = '中医诊断：感冒 — 风寒束表证\n西医诊断：急性上呼吸道感染'
    const { snap, restored } = writeThenUndo(RECORD, '中医诊断', fix)
    expect(snap.siblings?.map(s => s.prefix)).toEqual(['西医诊断：'])
    expect(restored).toBe(RECORD)
  })

  test('复现 2 撤销：处理意见 + 治则治法都回到占位符', () => {
    const fix = '治则治法：疏风散寒\n处理意见：联调测试，无实际处置'
    expect(writeThenUndo(RECORD, '处理意见', fix).restored).toBe(RECORD)
  })

  test('连带子行原本不存在 → 撤销时删掉插入的行', () => {
    const base = RECORD.replace('\n注意事项：[未填写，需补充]', '')
    const { written, restored } = writeThenUndo(base, '处理意见', '口服布洛芬\n注意事项：忌辛辣')
    expect(written).toContain('注意事项：忌辛辣')
    expect(restored).not.toContain('注意事项')
    expect(restored).toContain('处理意见：[未填写，需补充]')
  })

  test('连带子行之后又被别的卡片改写 → 撤销本卡不冲掉后来的修改', () => {
    const fix = '中医诊断：感冒 — 风寒束表证\n西医诊断：急性上呼吸道感染'
    const snap = snapshotFieldState(RECORD, '中医诊断', fix)
    const written = writeSectionToRecord(RECORD, '中医诊断', fix)
    // 医生随后在「西医诊断」卡片又写了一次
    const later = writeSectionToRecord(written, '西医诊断', '病毒性感冒')
    const restored = restoreFieldState(later, '中医诊断', snap)
    expect(restored).toContain('中医诊断：头痛 — 风邪上扰证')
    expect(restored).toContain('西医诊断：病毒性感冒')
  })

  test('不传 fixText 的快照与旧行为一致（无 siblings 字段）', () => {
    expect(snapshotFieldState(RECORD, '中医诊断')).toEqual({
      state: 'value',
      value: '中医诊断：头痛 — 风邪上扰证',
    })
  })
})
