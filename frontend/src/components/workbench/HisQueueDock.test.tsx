/**
 * 叫号抽屉回写标签回归（2026-12-04 修复⑧）：
 *   his_finalized 显示橙色「HIS已定稿」且没有「重试」；真失败仍是红标 + 重试。
 * useHisQueue 整体 mock：本测试只看抽屉怎么渲染 writeback_status。
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { App } from 'antd'
import { afterEach, expect, it, vi } from 'vitest'
import type { HisQueueItem } from '@/hooks/useHisQueue'

const queue = vi.hoisted(() => ({ items: [] as HisQueueItem[] }))
vi.mock('@/hooks/useHisQueue', () => ({
  useHisQueue: () => ({
    enabled: true,
    connected: true,
    items: queue.items,
    refresh: vi.fn(),
    markCompleted: vi.fn(),
  }),
}))
vi.mock('@/services/api', () => ({ default: { post: vi.fn() } }))
vi.mock('@/services/messageBridge', () => ({
  message: { success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() },
}))

import HisQueueDock from './HisQueueDock'

afterEach(cleanup)

/** 构造一条已签发的队列条目 */
const item = (id: string, name: string, wb: string): HisQueueItem => ({
  encounter_id: id,
  patient_name: name,
  status: 'completed',
  writeback_status: wb,
})

it('his_finalized 显示「HIS已定稿」且无重试，write_failed 仍有重试', async () => {
  queue.items = [item('enc-a', '张三', 'his_finalized'), item('enc-b', '李四', 'write_failed')]
  render(
    <App>
      <HisQueueDock onOpen={vi.fn()} />
    </App>
  )
  // 点悬浮按钮打开抽屉
  fireEvent.click(document.querySelector('.ant-float-btn')!)
  expect(await screen.findByText('HIS已定稿')).toBeTruthy()
  expect(screen.getByText('回写失败')).toBeTruthy()
  // 只有李四那条（真失败）有重试
  expect(screen.getAllByText('重试')).toHaveLength(1)
  const finalizedRow = screen.getByText('张三').closest('.ant-list-item')!
  expect(finalizedRow.textContent).not.toContain('重试')
})
