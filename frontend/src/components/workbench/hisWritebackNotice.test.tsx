/**
 * 回写结果提示回归（2026-12-04 修复⑧）：
 *   - 提示带患者姓名（缺姓名退就诊号，再缺用中性说法）
 *   - 同一接诊两次失败只保留一条通知（真实 antd 渲染计数）
 *   - 成功时关掉该接诊此前的失败通知
 *   - his_finalized 走 warning、会自动消失、不给重试
 */
import { act, cleanup, render } from '@testing-library/react'
import { App } from 'antd'
import type { NotificationInstance } from 'antd/es/notification/interface'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

vi.mock('@/services/messageBridge', () => ({
  message: { success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() },
}))

import { message } from '@/services/messageBridge'
import {
  canRetryWriteback,
  patientLabel,
  showWritebackResult,
  writebackNoticeKey,
} from './hisWritebackNotice'

/** 失败事件（后台自动补发每一轮都会再推一次同样的） */
const FAIL = {
  type: 'writeback_result',
  encounter_id: 'enc-a',
  ok: false,
  status: 'write_failed',
  message: 'HIS 返回写入失败',
  patient_name: '张三',
}

/** 渲染真实 antd App，拿到与 HisQueueDock 相同来源的 notification 实例 */
function renderNotificationHost(): NotificationInstance {
  let api: NotificationInstance | null = null
  function Grab() {
    api = App.useApp().notification
    return null
  }
  render(
    <App>
      <Grab />
    </App>
  )
  return api!
}

/** 当前页面上可见的通知条数 */
const noticeCount = () => document.querySelectorAll('.ant-notification-notice').length

beforeEach(() => {
  vi.clearAllMocks()
})
afterEach(() => {
  cleanup()
  document.body.innerHTML = ''
})

it('患者称呼：姓名 → 就诊号 → 中性说法，字段缺失不报错', () => {
  expect(patientLabel({ patient_name: '张三', visit_no: 'V1' })).toBe('患者「张三」')
  expect(patientLabel({ patient_name: '', visit_no: 'V1' })).toBe('就诊号 V1')
  expect(patientLabel({})).toBe('一位患者')
})

it('同一接诊两次失败只保留一条通知，且标题带患者姓名', async () => {
  const notification = renderNotificationHost()
  await act(async () => {
    showWritebackResult(FAIL, notification)
  })
  await act(async () => {
    showWritebackResult({ ...FAIL, message: '第二轮补发仍失败' }, notification)
  })
  expect(noticeCount()).toBe(1)
  expect(document.body.textContent).toContain('患者「张三」：病历回写 HIS 失败')
  expect(document.body.textContent).toContain('第二轮补发仍失败') // 内容已替换为最新一轮
})

it('不同接诊的失败各自一条，互不覆盖', async () => {
  const notification = renderNotificationHost()
  await act(async () => {
    showWritebackResult(FAIL, notification)
    showWritebackResult({ ...FAIL, encounter_id: 'enc-b', patient_name: '李四' }, notification)
  })
  expect(noticeCount()).toBe(2)
})

it('成功时关掉该接诊此前的失败通知，并给带姓名的成功提示', () => {
  const notification = {
    error: vi.fn(),
    warning: vi.fn(),
    destroy: vi.fn(),
  } as unknown as NotificationInstance
  showWritebackResult({ ...FAIL, ok: true, status: 'success' }, notification)
  expect(notification.destroy).toHaveBeenCalledWith(writebackNoticeKey('enc-a'))
  expect(message.success).toHaveBeenCalledWith({
    key: writebackNoticeKey('enc-a'),
    content: '患者「张三」：病历已自动回写 HIS',
  })
})

it('skipped 提示也带姓名（查不到姓名时退回就诊号）', () => {
  const notification = { destroy: vi.fn() } as unknown as NotificationInstance
  showWritebackResult(
    {
      type: 'writeback_result',
      encounter_id: 'enc-c',
      ok: false,
      status: 'skipped',
      visit_no: 'V9',
    },
    notification
  )
  expect(vi.mocked(message.warning).mock.calls[0][0]).toMatchObject({
    content: expect.stringContaining('就诊号 V9'),
  })
})

it('his_finalized 走 warning（非红色常驻），且不提供重试', () => {
  const notification = {
    error: vi.fn(),
    warning: vi.fn(),
    destroy: vi.fn(),
  } as unknown as NotificationInstance
  showWritebackResult({ ...FAIL, status: 'his_finalized' }, notification)
  expect(notification.error).not.toHaveBeenCalled()
  const cfg = vi.mocked(notification.warning).mock.calls[0][0]
  expect(cfg.key).toBe(writebackNoticeKey('enc-a')) // 同 key：替换掉此前的失败红框
  expect(cfg.duration).toBeGreaterThan(0) // 会自动消失
  expect(String(cfg.message)).toContain('患者「张三」')
  expect(String(cfg.description)).toContain('已签名定稿')
  expect(canRetryWriteback({ writeback_status: 'his_finalized' })).toBe(false)
  expect(canRetryWriteback({ writeback_status: 'write_failed' })).toBe(true)
  expect(canRetryWriteback({ writeback_status: 'success' })).toBe(false)
  expect(canRetryWriteback({ writeback_status: null })).toBe(false)
})

// ── 住院多文书按「接诊+文书」去重（2026-12-04）──────────────────────────────
it('通知 key 按接诊+文书；事件缺 record_key 时退回接诊级（兼容旧事件）', () => {
  expect(writebackNoticeKey('enc-a', 'course_record:1')).not.toBe(
    writebackNoticeKey('enc-a', 'course_record:2')
  )
  expect(writebackNoticeKey('enc-a', undefined)).toBe(writebackNoticeKey('enc-a'))
})

it('同一接诊 A 文书失败 + B 文书成功：A 的红框仍在', () => {
  // 用替身记录 key（jsdom 里 antd 关闭动画不移除节点，数 DOM 区分不出"已被关掉"）
  const notification = {
    error: vi.fn(),
    warning: vi.fn(),
    destroy: vi.fn(),
  } as unknown as NotificationInstance
  showWritebackResult({ ...FAIL, record_key: 'admission_note:1' }, notification)
  showWritebackResult(
    { ...FAIL, ok: true, status: 'success', record_key: 'course_record:1' },
    notification
  )
  const failKey = vi.mocked(notification.error).mock.calls[0][0].key
  // B 的成功不得关掉 A 的红框，成功轻提示也不能与 A 的红框同 key
  expect(notification.destroy).not.toHaveBeenCalledWith(failKey)
  expect(vi.mocked(message.success).mock.calls[0][0]).not.toMatchObject({ key: failKey })
})

it('同一份文书后来成功：只关掉这份文书自己的红框', () => {
  const notification = { destroy: vi.fn() } as unknown as NotificationInstance
  showWritebackResult(
    { ...FAIL, ok: true, status: 'success', record_key: 'admission_note:1' },
    notification
  )
  expect(notification.destroy).toHaveBeenCalledWith(writebackNoticeKey('enc-a', 'admission_note:1'))
})
