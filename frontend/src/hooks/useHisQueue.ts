/**
 * HIS 叫号队列 Hook（hooks/useHisQueue.ts）
 *
 * 数据两条腿（2026-08-11 业务联动）：
 *   1. 开页/重连时拉 GET /his/queue/today（DB 权威数据，推送丢了也不丢病人）
 *   2. POST /his/queue/stream SSE 长连接实时收事件（admit 叫号 / writeback_result）
 *
 * 连接管理：
 *   - 后端保险丝关闭（503）→ enabled=false，工作台完全隐藏叫号入口
 *   - SSE 断线指数退避重连（2s 起步、30s 封顶），重连成功后重拉队列
 *   - 全程用原生 fetch（不走 axios 拦截器），503/断线不弹全局错误 toast
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useAuthStore } from '@/store/authStore'
import { streamSSE } from '@/services/streamSSE'
import { reportCaught } from '@/sentry'
import { mergeWritebackEvent } from './hisWritebackStatus'

/** 今日队列条目（GET /his/queue/today 的 items 元素 / admit 事件字段子集） */
export interface HisQueueItem {
  encounter_id: string
  visit_no?: string | null
  patient_name: string
  gender?: string | null
  birth_date?: string | null
  dept_name?: string | null
  status: string // in_progress / completed
  is_first_visit?: boolean | null
  visited_at?: string | null
  /**
   * 回写状态：success / skipped / write_failed / refresh_failed / error / null(未触发)
   * / his_finalized（HIS 中该病历医生已签名定稿、拒绝覆盖；非故障，后端不再重发）
   */
  writeback_status?: string | null
  /**
   * 各文书回写状态 record_type:record_no → status（2026-12-04，住院多文书）：
   * 今日队列下发、实时事件按 record_key 只更新对应那份；writeback_status 取其中最差
   */
  writeback_records?: Record<string, string> | null
}

/** SSE 事件（admit / writeback_result / connected） */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type HisQueueEvent = { type: string; [key: string]: any }

interface UseHisQueueOptions {
  /** 收到新患者叫号事件（去重后的增量），由组件决定提示音/横幅/自动接诊 */
  onAdmit?: (item: HisQueueItem) => void
  /** 收到回写结果事件 */
  onWritebackResult?: (ev: HisQueueEvent) => void
}

/** 重连退避：起步 2s，翻倍封顶 30s */
const RECONNECT_BASE_MS = 2000
const RECONNECT_MAX_MS = 30000

/**
 * 从 admit 事件里取「展示字段」（2026-12-04 修复⑨）。
 *
 * HIS 客户端每次重连都会把同一就诊号重推一次（reused=True）。此前用事件新建
 * 整条覆盖，丢了 writeback_status、还把已签发（completed）的接诊改回待接诊，
 * 之后 refresh() 做 diff 看到 undefined → write_failed 就误判为"断线期间新的
 * 回写失败"反复弹窗。故事件只允许更新这些展示字段，status / writeback_status /
 * visited_at 等既有状态一律保留原条目的。值为 undefined（事件没带）的字段也
 * 不覆盖，免得把已知信息抹成空。
 */
function admitDisplayFields(ev: HisQueueEvent): Partial<HisQueueItem> {
  const fields: Partial<HisQueueItem> = {
    visit_no: ev.visit_no,
    patient_name: ev.patient_name,
    gender: ev.gender,
    birth_date: ev.birth_date,
    dept_name: ev.dept_name,
    is_first_visit: ev.is_first_visit,
  }
  // 剔除事件没带的键（undefined），只留真正有值或显式为 null 的
  return Object.fromEntries(
    Object.entries(fields).filter(([, v]) => v !== undefined)
  ) as Partial<HisQueueItem>
}

export function useHisQueue({ onAdmit, onWritebackResult }: UseHisQueueOptions = {}) {
  const token = useAuthStore(s => s.token)
  // enabled: null=探测中 false=保险丝关(隐藏入口) true=启用
  const [enabled, setEnabled] = useState<boolean | null>(null)
  const [connected, setConnected] = useState(false)
  const [items, setItems] = useState<HisQueueItem[]>([])
  // 回调经 ref 转发：SSE 循环只建一次，不因调用方每次渲染换回调而重连
  // （赋值放 effect 而非渲染期，符合 react ref 使用规则）
  const handlersRef = useRef({ onAdmit, onWritebackResult })
  useEffect(() => {
    handlersRef.current = { onAdmit, onWritebackResult }
  }, [onAdmit, onWritebackResult])

  // 上次快照（2026-08-29 离线审计修复）：断线窗口内叫号的患者此前只会无声
  // 出现在补拉列表里——提示音/横幅/自动接诊全挂在 SSE admit 事件上，错过就
  // 永远错过。补拉后与上次快照 diff，把漏掉的叫号/回写失败补成同款通知。
  // null = 首次加载（开页时队列里的存量患者不该触发一轮提示音轰炸）。
  const prevItemsRef = useRef<Map<string, HisQueueItem> | null>(null)
  // SSE 连续失败计数（2026-09-23 审计补）：连续第 5 次失败上报一次 Sentry
  const sseFailCountRef = useRef(0)

  /** 拉今日队列（开页 + 每次重连成功后调用）。返回是否可用（503 → false）。 */
  const refresh = useCallback(async (): Promise<boolean> => {
    if (!token) return false
    try {
      const res = await fetch('/api/v1/his/queue/today', {
        headers: { Authorization: `Bearer ${token}` },
      })
      if (res.status === 503) {
        // 保险丝跳闸留痕（2026-09-23 审计补）：中途 503 会让整个叫号入口
        // 从界面消失，无日志则医生报"按钮没了"时前端零线索
        console.warn('[his_queue] HIS 通道 503（保险丝关闭），叫号入口已隐藏')
        setEnabled(false)
        return false
      }
      // 401：token 已过期/失效，停止 SSE 重连循环（2026-08-11 审计修复）：
      // 否则会无限重连绕过全局登出。返回 false 让上层循环退出。
      if (res.status === 401) return false
      // 403：未改初始密码的账号被服务端硬拦（2026-08-13 第三轮审计修复）。
      // 这不是瞬时故障——不改密永远是 403，退避重连会在改密弹窗背后每 30 秒
      // 打一次服务器，改完密码前一直打。同 401 处理：退出循环，等重登/改密后
      // token 变化触发整个 effect 重建。
      if (res.status === 403) return false
      if (!res.ok) return true // 瞬时错误：保持现状，等下次重连再拉
      const data = (await res.json()) as { items: HisQueueItem[] }
      const fresh = data.items || []
      const prev = prevItemsRef.current
      if (prev) {
        for (const it of fresh) {
          const old = prev.get(it.encounter_id)
          // 断线窗口内的新叫号：补发 onAdmit（提示音/横幅/自动接诊与实时事件同款）
          if (!old && it.status === 'in_progress') {
            handlersRef.current.onAdmit?.(it)
          }
          // 断线窗口内的回写失败：补发红色驻留通知（回写失败要医生去 HIS 兜底，
          // 错过通知只剩抽屉里的红标，医生不开抽屉就永远不知道）
          const bad = it.writeback_status
          if (bad && bad !== 'success' && old?.writeback_status !== bad) {
            handlersRef.current.onWritebackResult?.({
              type: 'writeback_result',
              encounter_id: it.encounter_id,
              ok: false,
              status: bad,
              // 带上患者标识（修复⑧）：提示里要写明是哪位患者，免得医生开着
              // B 患者却以为弹的是 B 的回写结果
              patient_name: it.patient_name,
              visit_no: it.visit_no,
              message: '连接中断期间有病历回写未成功，请在叫号列表重试',
            })
          }
        }
      }
      prevItemsRef.current = new Map(fresh.map(x => [x.encounter_id, x]))
      setItems(fresh)
      setEnabled(true)
      return true
    } catch {
      return true // 网络抖动不改变 enabled 判定
    }
  }, [token])

  useEffect(() => {
    if (!token) return
    let stopped = false
    let ctrl: AbortController | null = null

    const run = async () => {
      // 先探测保险丝：503 直接收工，不建 SSE
      const ok = await refresh()
      if (stopped || !ok) return

      let delay = RECONNECT_BASE_MS
      while (!stopped) {
        ctrl = new AbortController()
        try {
          await streamSSE(
            '/api/v1/his/queue/stream',
            {},
            token,
            {
              onEvent: ev => {
                delay = RECONNECT_BASE_MS // 收到任何事件说明链路健康，重置退避
                if (ev.type === 'connected') {
                  setConnected(true)
                  sseFailCountRef.current = 0
                  return
                }
                if (ev.type === 'admit') {
                  const id: string = ev.encounter_id
                  const display = admitDisplayFields(ev)
                  // 全新条目才按事件新建：状态固定为待接诊、到达时间取当前
                  const fresh: HisQueueItem = {
                    encounter_id: id,
                    patient_name: '',
                    ...display,
                    status: 'in_progress',
                    visited_at: new Date().toISOString(),
                  }
                  // 队列合并（修复⑨）：已有条目原地只更新展示字段、保留既有状态与
                  // 位置（厂商每 ~90 秒重推一次，挪位置会让列表不停跳动）；没有才插到队首
                  setItems(prev =>
                    prev.some(x => x.encounter_id === id)
                      ? prev.map(x => (x.encounter_id === id ? { ...x, ...display } : x))
                      : [fresh, ...prev]
                  )
                  // 同步 diff 快照（同样合并而非覆盖）：实时事件已通知过，重连补拉
                  // 不再重复通知；保留旧快照的 writeback_status，refresh 才不会误报
                  const snapOld = prevItemsRef.current?.get(id)
                  const merged = snapOld ? { ...snapOld, ...display } : fresh
                  prevItemsRef.current?.set(id, merged)
                  // 重复推送（医生在 HIS 反复打开 / 厂商客户端重连）不再横幅打扰
                  if (!ev.reused) handlersRef.current.onAdmit?.(merged)
                  return
                }
                if (ev.type === 'writeback_result') {
                  // 后端回写事件不带患者信息：按 encounter_id 从队列快照补上姓名与
                  // 就诊号（修复⑧），提示才能写明是哪位患者的病历
                  const snap = prevItemsRef.current?.get(ev.encounter_id)
                  handlersRef.current.onWritebackResult?.({
                    ...ev,
                    patient_name: ev.patient_name ?? snap?.patient_name,
                    visit_no: ev.visit_no ?? snap?.visit_no,
                  })
                  // 同步 diff 快照（同 admit：防重连补拉重复通知）。换成新对象而非
                  // 原地改：快照对象与 items 状态里的条目是同一引用，原地改会偷改 React 状态。
                  // 回写状态按文书合并、取最差（2026-12-04）：与 DB 的最差状态同口径，
                  // 补拉 diff 才不会把"另一份文书仍失败"误报成断线期间的新失败
                  if (snap) {
                    prevItemsRef.current?.set(ev.encounter_id, {
                      ...snap,
                      // 与下方队列条目同口径：成功即视为已签发
                      status: ev.ok ? 'completed' : snap.status,
                      ...mergeWritebackEvent(snap, ev),
                    })
                  }
                  // 同步队列条目：成功则标记已签发；回写状态按文书合并、展示取最差
                  // （住院多文书时 B 文书成功不会抹掉 A 文书的失败红标与重试入口）
                  setItems(prev =>
                    prev.map(x =>
                      x.encounter_id === ev.encounter_id
                        ? {
                            ...x,
                            status: ev.ok ? 'completed' : x.status,
                            ...mergeWritebackEvent(x, ev),
                          }
                        : x
                    )
                  )
                }
              },
            },
            { signal: ctrl.signal }
          )
        } catch (e) {
          if ((e as Error)?.name === 'AbortError') break
          // 403 与 401 同理：不是瞬时故障，重连多少次都还是 403，直接退出循环。
          // streamSSE 对非 2xx 抛的是 Error("HTTP <status>…")——2026-09-23 起
          // 消息尾部还带 rid 短码，故用 startsWith 而非全等（全等会让 401
          // 匹配失败、退化成登出后无限重连）
          const msg = (e as Error)?.message || ''
          if (msg.startsWith('HTTP 401') || msg.startsWith('HTTP 403')) break
          // 其余断线/HTTP 错误：走退避重连——连续失败留痕（2026-09-23 审计补：
          // 叫号流坏死此前只有抽屉红点，医生不开抽屉无人知晓）
          sseFailCountRef.current += 1
          console.warn(`[his_queue] SSE 断开第 ${sseFailCountRef.current} 次: ${msg.slice(0, 80)}`)
          if (sseFailCountRef.current === 5) {
            reportCaught(e, 'his_queue.sse_repeated_failure')
          }
        }
        setConnected(false)
        if (stopped) break
        await new Promise(r => setTimeout(r, delay))
        delay = Math.min(delay * 2, RECONNECT_MAX_MS)
        // 重连前重拉队列：断线期间的推送事件可能已丢，DB 是权威
        const stillOk = await refresh()
        if (!stillOk) break
      }
    }

    void run()
    return () => {
      stopped = true
      ctrl?.abort()
    }
    // refresh 依赖 token；token 变化（重登）时整个循环重建
  }, [token, refresh])

  /** 手动把某接诊标记为已完成（签发后本地即时反馈，不等 SSE） */
  const markCompleted = useCallback((encounterId: string) => {
    setItems(prev =>
      prev.map(x => (x.encounter_id === encounterId ? { ...x, status: 'completed' } : x))
    )
  }, [])

  return { enabled: enabled === true, connected, items, refresh, markCompleted }
}
