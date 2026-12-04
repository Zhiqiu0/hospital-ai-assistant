/**
 * useHisQueue 回归（2026-12-04 修复⑨⑧）：
 *   - HIS 客户端重连会把同一就诊号 reused 重推：不得冲掉既有状态，
 *     之后 refresh() 也不得把旧的回写失败误报成"断线期间新失败"
 *   - 回写结果事件要补上患者姓名，供提示写明是哪位患者
 * SSE 用 mock 接管：只抓住 onEvent，流保持挂起直到被 abort。
 */
import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { SSEHandlers } from '@/services/streamSSE'

// 抓住 hook 传给 streamSSE 的事件回调，测试里手动"推送"事件
const sse = vi.hoisted(() => ({ onEvent: null as SSEHandlers['onEvent'] | null }))
vi.mock('@/services/streamSSE', () => ({
  streamSSE: vi.fn(
    (_url: string, _body: unknown, _token: string, h: SSEHandlers, o?: { signal?: AbortSignal }) =>
      new Promise((_resolve, reject) => {
        sse.onEvent = h.onEvent ?? null
        // 卸载时 abort → 按真实实现抛 AbortError，让重连循环正常退出
        o?.signal?.addEventListener('abort', () => {
          const e = new Error('aborted')
          e.name = 'AbortError'
          reject(e)
        })
      })
  ),
}))
vi.mock('@/sentry', () => ({ reportCaught: vi.fn() }))

import { useAuthStore } from '@/store/authStore'
import { useHisQueue, type HisQueueItem } from './useHisQueue'

/** 今日队列接口的模拟返回（每次 refresh 都返回这份 DB 权威数据） */
let dbItems: HisQueueItem[] = []
const fetchMock = vi.fn(async () => ({
  status: 200,
  ok: true,
  json: async () => ({ items: dbItems.map(x => ({ ...x })) }),
}))

/** 已签发且回写失败的旧接诊（就是"今天被反复弹窗"的那一条） */
const OLD_FAILED: HisQueueItem = {
  encounter_id: 'enc-a',
  visit_no: 'V001',
  patient_name: '张三',
  dept_name: '内科',
  status: 'completed',
  writeback_status: 'write_failed',
  visited_at: '2026-12-04T01:00:00.000Z',
}

beforeEach(() => {
  vi.stubGlobal('fetch', fetchMock)
  fetchMock.mockClear()
  sse.onEvent = null
  useAuthStore.setState({ token: 'test-token' })
  dbItems = [OLD_FAILED]
})
afterEach(() => {
  vi.unstubAllGlobals()
})

/** 渲染 hook 并等到首次拉队列完成、SSE 已建立 */
async function setup() {
  const onAdmit = vi.fn()
  const onWritebackResult = vi.fn()
  const view = renderHook(() => useHisQueue({ onAdmit, onWritebackResult }))
  await waitFor(() => expect(sse.onEvent).not.toBeNull())
  return { ...view, onAdmit, onWritebackResult }
}

/** 模拟厂商客户端重连时的 reused 重推（字段与后端 publish_admit_event 一致） */
function pushReusedAdmit() {
  act(() => {
    sse.onEvent!({
      type: 'admit',
      encounter_id: 'enc-a',
      visit_no: 'V001',
      patient_name: '张三',
      gender: '男',
      birth_date: '1980-01-01',
      dept_name: '内科',
      is_first_visit: false,
      reused: true,
    })
  })
}

it('admit reused 重推后 refresh() 不再误报"断线期间回写失败"', async () => {
  const { result, onWritebackResult, onAdmit, unmount } = await setup()
  pushReusedAdmit()
  // 打开抽屉 / SSE 重连都会调 refresh：DB 状态没变，不应再弹任何回写提示
  await act(async () => {
    await result.current.refresh()
  })
  expect(onWritebackResult).not.toHaveBeenCalled()
  expect(onAdmit).not.toHaveBeenCalled() // reused 不触发横幅
  unmount()
})

it('已签发（completed）条目被重推后仍是 completed，回写状态保留', async () => {
  const { result, unmount } = await setup()
  pushReusedAdmit()
  const a = result.current.items.find(x => x.encounter_id === 'enc-a')!
  expect(a.status).toBe('completed')
  expect(a.writeback_status).toBe('write_failed')
  expect(a.visited_at).toBe(OLD_FAILED.visited_at) // 到达时间不被重推刷新
  expect(a.gender).toBe('男') // 事件带来的展示字段照常更新
  unmount()
})

it('首次推送（reused=False）的新患者照常插入队首并触发 onAdmit', async () => {
  const { result, onAdmit, unmount } = await setup()
  act(() => {
    sse.onEvent!({ type: 'admit', encounter_id: 'enc-b', patient_name: '李四', reused: false })
  })
  expect(result.current.items[0]).toMatchObject({ encounter_id: 'enc-b', status: 'in_progress' })
  expect(onAdmit).toHaveBeenCalledTimes(1)
  expect(onAdmit.mock.calls[0][0]).toMatchObject({ patient_name: '李四', status: 'in_progress' })
  unmount()
})

it('真实的断线期间新失败仍会补发，且带患者姓名', async () => {
  dbItems = [{ ...OLD_FAILED, writeback_status: null }]
  const { result, onWritebackResult, unmount } = await setup()
  pushReusedAdmit()
  dbItems = [OLD_FAILED] // 断线期间 DB 里变成了 write_failed
  await act(async () => {
    await result.current.refresh()
  })
  expect(onWritebackResult).toHaveBeenCalledTimes(1)
  expect(onWritebackResult.mock.calls[0][0]).toMatchObject({
    encounter_id: 'enc-a',
    status: 'write_failed',
    patient_name: '张三',
  })
  unmount()
})

it('SSE 回写结果事件按 encounter_id 补上患者姓名与就诊号', async () => {
  const { onWritebackResult, unmount } = await setup()
  act(() => {
    // 后端事件本身不带患者字段
    sse.onEvent!({ type: 'writeback_result', encounter_id: 'enc-a', ok: true, status: 'success' })
  })
  expect(onWritebackResult.mock.calls[0][0]).toMatchObject({
    patient_name: '张三',
    visit_no: 'V001',
  })
  unmount()
})

// ── 住院多文书：队列状态按文书维护、展示取最差（2026-12-04）────────────────────
it('A 文书失败 + B 文书成功事件：队列仍显示失败，补拉也不误报', async () => {
  dbItems = [{ ...OLD_FAILED, writeback_records: { 'admission_note:1': 'write_failed' } }]
  const { result, onWritebackResult, unmount } = await setup()
  act(() => {
    sse.onEvent!({
      type: 'writeback_result',
      encounter_id: 'enc-a',
      ok: true,
      status: 'success',
      record_key: 'course_record:1',
    })
  })
  const a = result.current.items.find(x => x.encounter_id === 'enc-a')!
  expect(a.writeback_status).toBe('write_failed') // 最差的那份仍是 A 的失败
  expect(a.writeback_records).toEqual({
    'admission_note:1': 'write_failed',
    'course_record:1': 'success',
  })
  // 断线重连补拉：DB 最差状态仍是 write_failed，与快照一致 → 不再补发"断线期间失败"
  dbItems = [
    {
      ...OLD_FAILED,
      writeback_records: { 'admission_note:1': 'write_failed', 'course_record:1': 'success' },
    },
  ]
  await act(async () => {
    await result.current.refresh()
  })
  expect(onWritebackResult).toHaveBeenCalledTimes(1) // 只有实时那一条
  unmount()
})

it('A 文书之后补成功：队列转为成功', async () => {
  dbItems = [{ ...OLD_FAILED, writeback_records: { 'admission_note:1': 'write_failed' } }]
  const { result, unmount } = await setup()
  act(() => {
    sse.onEvent!({
      type: 'writeback_result',
      encounter_id: 'enc-a',
      ok: true,
      status: 'success',
      record_key: 'admission_note:1',
    })
  })
  expect(result.current.items[0].writeback_status).toBe('success')
  unmount()
})

it('旧事件（不带 record_key）按接诊级整体覆盖，保持旧行为', async () => {
  dbItems = [{ ...OLD_FAILED, writeback_records: { 'admission_note:1': 'write_failed' } }]
  const { result, unmount } = await setup()
  act(() => {
    sse.onEvent!({ type: 'writeback_result', encounter_id: 'enc-a', ok: true, status: 'success' })
  })
  expect(result.current.items[0].writeback_status).toBe('success')
  unmount()
})
