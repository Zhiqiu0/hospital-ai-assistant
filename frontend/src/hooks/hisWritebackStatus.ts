/**
 * 叫号队列条目的回写状态：按文书维护、展示取最差（hooks/hisWritebackStatus.ts）
 *
 * 2026-12-04 新增。住院一次接诊有多份文书（入院记录 / 病程 / 出院小结…），各有回写
 * 状态。此前收到回写事件就把条目的 writeback_status 直接设成事件状态——B 文书成功会
 * 把 A 文书的失败从队列里抹掉，与后端「多文书取最差」口径不一致；断线补拉时快照与
 * DB 的最差状态又对不上，还会误报"断线期间回写失败"。
 * 现在条目上维护 writeback_records（record_key → status），事件只更新对应那份，
 * writeback_status 恒等于其中最差的一档。
 */
import type { HisQueueEvent, HisQueueItem } from './useHisQueue'

/**
 * 最差顺序（越靠前越差），必须与后端 his_adapter/writeback_status.py 一致：
 * write_failed > refresh_failed > error > skipped > his_finalized > success
 */
const SEVERITY = [
  'write_failed',
  'refresh_failed',
  'error',
  'skipped',
  'his_finalized',
  'success',
] as const

/** 各文书状态里取最差的一档；没有任何认得的状态返回 null */
export function worstWritebackStatus(records: Record<string, string>): string | null {
  const statuses = new Set(Object.values(records))
  return SEVERITY.find(s => statuses.has(s)) ?? null
}

/**
 * 把一条 writeback_result 事件合进队列条目，返回需要更新的回写字段。
 *
 * - 事件带 record_key：只更新这份文书的状态，展示取所有文书里最差的；
 * - 旧事件不带 record_key（或后端拿不到文书标识）：按接诊级整体覆盖，保持旧行为。
 */
export function mergeWritebackEvent(
  item: Pick<HisQueueItem, 'writeback_records' | 'writeback_status'>,
  ev: HisQueueEvent
): Pick<HisQueueItem, 'writeback_records' | 'writeback_status'> {
  const key: string | undefined = ev.record_key
  if (!key) {
    // 接诊级结果：以它为准（空串键代表"接诊级"，后续文书级事件照常与它一起取最差）
    return { writeback_records: { '': ev.status }, writeback_status: ev.status }
  }
  const records = { ...(item.writeback_records ?? {}), [key]: ev.status as string }
  return {
    writeback_records: records,
    writeback_status: worstWritebackStatus(records) ?? ev.status,
  }
}
