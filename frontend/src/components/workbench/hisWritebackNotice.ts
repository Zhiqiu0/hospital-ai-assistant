/**
 * HIS 回写结果提示（components/workbench/hisWritebackNotice.ts）
 *
 * 从 HisQueueDock 拆出（2026-12-04 修复⑧），集中管理回写结果的弹窗规则：
 *   1. 提示必须带患者姓名：回写是后台异步完成的，结果到达时医生往往已经切到
 *      别的患者——不写明是谁，医生会把 A 患者的结果当成当前 B 患者的。
 *   2. 同一份文书只留一条：通知用固定 key（按「接诊+文书」，事件缺 record_key 时
 *      退回按接诊），状态更新时替换旧的那条而不是追加；后台自动补发每失败一轮就叠
 *      一条红框的问题因此消失。成功 / 未回写时只关掉**同一份文书**此前的失败通知——
 *      住院多文书时 B 文书成功不能关掉 A 文书的失败红框（2026-12-04）。
 *   3. his_finalized（HIS 中该病历医生已签名定稿、拒绝覆盖）不是故障、后端也
 *      不会再重发：走黄色 warning、会自动消失，且不提供重试（重试也会被拒）。
 */
import type { NotificationInstance } from 'antd/es/notification/interface'
import { message } from '@/services/messageBridge'
import type { HisQueueEvent, HisQueueItem } from '@/hooks/useHisQueue'

/** HIS 已签名定稿、拒绝覆盖的回写状态值（与后端约定） */
export const HIS_FINALIZED = 'his_finalized'

/**
 * 回写结果通知固定 key：同一份文书后到的结果替换先到的，不叠加。
 * recordKey（record_type:record_no）缺省时退回接诊级 key，兼容不带文书标识的旧事件
 * 与手动重试的同步结果。
 */
export function writebackNoticeKey(encounterId: string, recordKey?: string | null): string {
  return recordKey ? `his-writeback-${encounterId}-${recordKey}` : `his-writeback-${encounterId}`
}

/**
 * 提示里称呼患者：优先姓名；没有姓名退回就诊号；都没有用中性说法。
 * 任何字段缺失都不报错（补拉 / 实时事件里患者字段都可能为空）。
 */
export function patientLabel(ev: {
  patient_name?: string | null
  visit_no?: string | null
}): string {
  if (ev.patient_name) return `患者「${ev.patient_name}」`
  if (ev.visit_no) return `就诊号 ${ev.visit_no}`
  return '一位患者'
}

/**
 * 队列抽屉里该条目是否提供「重试」：只有真失败才给。
 * success 无需重试；his_finalized 重试也会被 HIS 拒绝，给了只会误导医生。
 */
export function canRetryWriteback(item: Pick<HisQueueItem, 'writeback_status'>): boolean {
  const st = item.writeback_status
  return !!st && st !== 'success' && st !== HIS_FINALIZED
}

/** 弹出一条回写结果提示（同一接诊按 key 替换，详见文件头） */
export function showWritebackResult(ev: HisQueueEvent, notification: NotificationInstance): void {
  const key = writebackNoticeKey(ev.encounter_id, ev.record_key)
  const who = patientLabel({ patient_name: ev.patient_name, visit_no: ev.visit_no })
  // 定稿拒绝覆盖：先于 ok 判断——无论后端 ok 标成什么，都按"非故障警示"处理
  if (ev.status === HIS_FINALIZED) {
    notification.warning({
      key, // 同 key：替换掉该文书此前的失败红框
      message: `${who}：HIS 病历已定稿，本次未覆盖`,
      description: 'HIS 中该次病历已签名定稿，本次未覆盖。如需更正请在 HIS 内修订。',
      duration: 15, // 非故障，不常驻；给足阅读时间后自动消失
      placement: 'topRight',
    })
    return
  }
  if (ev.ok) {
    // 成功：关掉该文书此前的失败通知，再给轻提示（message 也用同 key 防叠加）
    notification.destroy(key)
    message.success({ key, content: `${who}：病历已自动回写 HIS` })
    return
  }
  if (ev.status === 'skipped') {
    // 未回写（HIS 连接不在线）：同样以最新状态为准，关掉旧的失败红框
    notification.destroy(key)
    message.warning({ key, content: `${who}：病历已签发，但 HIS 连接不在线，未能回写` })
    return
  }
  notification.error({
    key, // 同 key：后台每补发失败一轮只更新这一条，不再新增
    message: `${who}：病历回写 HIS 失败`,
    description: `${ev.message || ev.status}。请在 HIS 中人工核对/补录本次病历。`,
    duration: 0, // 不自动消失，医生必须看到
    placement: 'topRight',
  })
}
