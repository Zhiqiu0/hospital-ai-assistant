"""HIS 病历回写对账（his_adapter/writeback_reconcile.py）

2026-08-11 病历安全——第一版 HIS 对接的核心是病历回写，回写一旦静默失败，
病历就在 HIS 病案里缺失（合规问题），而原先既不自动重投、也不告警，全靠医生
自己刷叫号队列肉眼发现（真网已踩过 doctor_code 为空的坑）。

本模块提供后台对账：周期扫描「已签发但回写未成功」的 HIS 来源接诊，自动重投；
连续重投耗尽仍失败则记 error 日志（经 Sentry 上报告警），标记不再重试，避免刷屏。

状态记在 encounter.his_external_ref.writeback_records[record_type:record_no]
（2026-08-29 粒度下沉：每份文书各自一份状态，接诊级 writeback 只做队列展示）：
  status              : send_writeback 写入的最终状态（success/skipped/write_failed/...）
  reconcile_attempts  : 本对账任务对该文书累计重投次数
  reconcile_exhausted : True 表示已达上限、放弃自动重投（待人工处理）

2026-12-04：refresh_failed 只补发刷新不重发整份；his_finalized（HIS 已定稿拒收）
不在重投集合里；对账节流改为全局每周期最多一轮（见 reconcile_loop）。
候选筛选与计数落库拆到 writeback_reconcile_store.py（本模块再导出旧名字）。

调用：main.py lifespan 起 reconcile_loop 常驻任务（受 HIS 保险丝保护）。
"""
import asyncio
import logging

from app.config import settings
from app.his_adapter.writeback_reconcile_store import (  # noqa: F401  再导出，保持旧导入面
    _RETRYABLE_STATUSES, RECONCILE_WINDOW_DAYS, SCAN_LIMIT, _entry_key,
    _find_candidates, _mark_reconcile, _reset_reconcile_attempts,
)
from app.his_adapter.ws_manager import his_ws_manager

logger = logging.getLogger(__name__)

RECONCILE_INTERVAL_SECONDS = 300   # 对账周期：全局（跨 worker）每 5 分钟最多一轮
MAX_RECONCILE_ATTEMPTS = 5         # 自动重投上限，超过报警并停手
# 「频率闸门」与「互斥锁」拆成两个 Redis 键（2026-12-04 二次修订）：
# 此前一把锁兼做两件事（TTL=周期 300s、跑完不释放），但单条回写最坏可超 120s
# （WS 有多条半死连接时逐条换线、每条消息 40s；HTTP 写入+刷新约 186s），
# 300s 的锁会在处理途中过期，另一 worker 可能并发重投同一条，HIS 收到双份病历。
#   闸门键：SET NX EX=周期，**不释放**——抢到才跑本周期，本周期内不会再跑第二轮；
#   互斥锁：TTL 远大于单轮最坏耗时，本轮结束（含异常）**释放**；持锁 worker 崩溃时
#           锁到期自愈。沿用旧键名：滚动发版新旧代码共存时，老代码抢的也是这个键，
#           两边天然互斥，不会双跑。
RECONCILE_GATE_KEY = "his:wb:reconcile:gate"
GATE_TTL_SECONDS = RECONCILE_INTERVAL_SECONDS
RECONCILE_LOCK_KEY = "his:wb:reconcile:lock"
# 900s（2026-12-04）：发版时进程被杀来不及释放锁，对账最多停 15 分钟而非 30 分钟；
# 仍远大于单轮预算 240s + 单条最坏约 365s。
LOCK_TTL_SECONDS = 900
# 单轮预算：抢到后 240s 起不再开始新条目，剩余留待下轮。240s + 单条最坏耗时
# 小于互斥锁 TTL 900s，锁不会在处理途中过期。
ROUND_BUDGET_SECONDS = 240


async def reconcile_once(deadline: float | None = None) -> int:
    """跑一轮对账：重投未成功的回写，返回本轮处理的条数。

    Args:
        deadline: asyncio 事件循环时刻（loop.time() 口径）。到点即不再开始新条目，
            剩余候选留给下一轮——用于保证持锁时长远小于互斥锁 TTL（见
            ROUND_BUDGET_SECONDS 说明）。None=不限（单测用）。
    """
    from app.database import AsyncSessionLocal
    from app.his_adapter.writeback_sender import send_refresh_only, send_writeback

    async with AsyncSessionLocal() as db:
        candidates = await _find_candidates(db)

    processed = 0
    for enc, rec in candidates:
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            logger.info("his_wb.reconcile: 触达本轮截止时间，剩余 %d 条留待下轮",
                        len(candidates) - processed)
            break
        key = _entry_key(rec)
        wb = ((enc.his_external_ref or {}).get("writeback_records") or {}).get(key) or {}
        attempts = int(wb.get("reconcile_attempts") or 0)
        if attempts >= MAX_RECONCILE_ATTEMPTS and wb.get("status") == "skipped":
            # 厂商整体离线不判"永久放弃"（2026-08-13 第五轮审计修复）：
            # skipped 的含义是"WS 与 HTTP 都不在线"，即 HIS 侧整体离线，
            # 跟"推过去但失败了"是两回事。原先它也照样触发 exhausted，
            # 于是 HIS 停机半小时（5 轮 × 5 分钟）就把全院当天病历统统标记成
            # 永久放弃——等 HIS 恢复也不会再补推，而这正是对账存在的全部意义。
            # 改为：照常告警（运维要知道 HIS 断了），但重置计数继续重试，
            # 等对方恢复自动补上。重试成本极低（5 分钟一轮、每轮上限 200 条）。
            logger.error(
                "his_wb.reconcile_offline: HIS 持续离线导致病历回写累计 %d 轮未送达，"
                "已告警但继续重试（不放弃）encounter=%s visit_no=%s record=%s",
                attempts, enc.id, enc.visit_no, key,
            )
            async with AsyncSessionLocal() as db:
                await _reset_reconcile_attempts(db, enc.id, key)
            continue
        if attempts >= MAX_RECONCILE_ATTEMPTS:
            # 达上限：记 error（Sentry 告警）+ 标记耗尽，停止自动重投
            logger.error(
                "his_wb.reconcile_exhausted: 病历回写连续 %d 次失败仍未成功，需人工处理 "
                "encounter=%s visit_no=%s record=%s status=%s",
                attempts, enc.id, enc.visit_no, key, wb.get("status"),
            )
            async with AsyncSessionLocal() as db:
                await _mark_reconcile(db, enc.id, key, exhausted=True)
            continue
        # refresh_failed 只补发刷新（2026-12-04）：写入其实已成功（HIS 回过 code=0），
        # 整份重投既是无意义重复写入，也是「覆盖 HIS 已定稿病历」的主要风险来源。
        # 本地执行与跨 worker 广播两条路都带上这个标记，由执行端调 send_refresh_only。
        refresh_only = wb.get("status") == "refresh_failed"
        # 跨 worker 盲区修复（2026-09-23 复检彩排实锤）：reconcile 此前一律
        # 本地直调 send_writeback，而 ws_manager 是**进程内**注册表——生产
        # --workers 2 时厂商连接与对账锁各有 50% 概率落在不同进程，异
        # 进程时重投永远 skipped，步骤单承诺的"5 分钟内自动补投"不成立
        # （此前三轮彩排全过纯属连接与锁同进程的运气；本轮 p=20 对账
        # p=21 连接，340s 两轮全 skipped 才现形）。签发钩子 8-11 就有的
        # 广播+抢占通道，对账这条路漏接了。
        # 本进程无连接且无 HTTP 回落地址时改走 dispatch 广播：先 +1 计数
        # 保 exhausted 语义（执行成功时 sender 落库会清零计数）。
        # 2026-12-04 补：本进程有连接、但不是该就诊的来源连接时也走广播，让来源连接所在
        # worker 优先执行（与 dispatch_writeback 的路由规则一致），避免发到不相干的诊室。
        visit = enc.visit_no or ""
        local_is_source = his_ws_manager.has_connection() and (
            not visit or his_ws_manager.has_visit(visit))
        if not local_is_source and not settings.his_writeback_url:
            from app.his_adapter.writeback_dispatch import dispatch_writeback
            async with AsyncSessionLocal() as db:
                await _mark_reconcile(db, enc.id, key, exhausted=False)
            await dispatch_writeback(
                enc.id, str(enc.doctor_id or ""), enc.visit_no or "",
                record_id=rec.id, refresh_only=refresh_only,
            )
            processed += 1
            logger.info("his_wb.reconcile: 本进程无来源连接，重投已广播跨 worker 执行 "
                        "encounter=%s record=%s refresh_only=%s", enc.id, key, refresh_only)
            continue
        # 重投：send_writeback / send_refresh_only 都会重新落库该文书状态
        try:
            async with AsyncSessionLocal() as db:
                if refresh_only:
                    result = await send_refresh_only(db, enc.id, record_id=rec.id)
                else:
                    result = await send_writeback(db, enc.id, record_id=rec.id)
            # 只有失败才累计对账次数（2026-08-29 第五轮审计）：成功时 sender
            # 已把计数清零，这里再无条件 +1 会在 success 记录上残留
            # attempts=1，下次失败从 1 起算，5 次上限实际只剩 4 次。
            if not result.ok:
                async with AsyncSessionLocal() as db:
                    await _mark_reconcile(db, enc.id, key, exhausted=False)
            processed += 1
            logger.info("his_wb.reconcile: 重投 encounter=%s record=%s refresh_only=%s → %s",
                        enc.id, key, refresh_only, result.status)
        except Exception:
            logger.exception("his_wb.reconcile: 重投异常 encounter=%s record=%s",
                             enc.id, key)
            # 异常也计数（2026-09-23 日志审计修）：此前抛异常不走 _mark_reconcile，
            # attempts 永不累计 → exhausted 的"需人工处理"告警永远不来，同一条
            # 坏数据每 5 分钟刷一条 traceback 且没有收敛信号。异常与"推送失败"
            # 同语义：5 轮后停手转人工
            try:
                async with AsyncSessionLocal() as db:
                    await _mark_reconcile(db, enc.id, key, exhausted=False)
            except Exception:
                logger.exception("his_wb.reconcile: 异常计数落库失败 encounter=%s", enc.id)
    return processed


async def _run_round_if_due() -> bool:
    """抢互斥锁 + 本周期闸门，都抢到才跑一轮；返回是否真的跑了（单测直接驱动它）。

      - 互斥：先抢互斥锁 RECONCILE_LOCK_KEY（TTL 900s），抢不到说明有 worker 正在跑
        （或滚动发版时老代码持着旧锁），直接跳过；本轮结束无论成败都释放；
      - 节流：再抢闸门 RECONCILE_GATE_KEY（EX=周期，不释放），抢不到说明本周期已跑过，
        释放互斥锁后跳过——于是全局每 5 分钟最多一轮，与各 worker 的 sleep 相位无关；
        先锁后闸：没抢到锁时不消耗闸门，老锁到期后不用再空等一个周期；
      - 预算：抢到后 ROUND_BUDGET_SECONDS 起不再开始新条目；
      - 自愈：持锁 worker 崩溃，互斥锁到期自动消失，闸门下周期自然放行。
    fail_open=False 保持不变：Redis 不可用时这轮不做，宁缺勿双写。
    """
    from app.services.redis_cache import redis_cache

    token = await redis_cache.acquire_lock(
        RECONCILE_LOCK_KEY, ttl=LOCK_TTL_SECONDS, fail_open=False
    )
    if token is None:
        return False  # 正在有 worker 跑 / Redis 不可用 → 跳过
    try:
        gate = await redis_cache.acquire_lock(
            RECONCILE_GATE_KEY, ttl=GATE_TTL_SECONDS, fail_open=False
        )
        if gate is None:
            return False  # 本周期已有 worker 跑过 / Redis 不可用 → 跳过
        deadline = asyncio.get_running_loop().time() + ROUND_BUDGET_SECONDS
        n = await reconcile_once(deadline=deadline)
        if n:
            logger.info("his_wb.reconcile: 本轮重投 %d 条", n)
        return True
    finally:
        # 互斥锁只管「正在跑」：本轮结束（含异常、含没抢到闸门）立即释放
        await redis_cache.release_lock(RECONCILE_LOCK_KEY, token)


async def reconcile_loop() -> None:
    """回写对账常驻任务（main.py lifespan 启动，受 HIS 保险丝保护）。

    多 worker 防重：每轮先抢 Redis 互斥锁与闸门，只让一个 worker 真正对账，避免两 worker
    同时重投同一接诊造成 HIS 双写。

    2026-08-13 第二轮审计修复两处（本次改动保留）：
      1. fail_open=False——生产是 2 worker（不是注释原先假设的单进程），
         Redis 挂时若 fail-open 两个 worker 会同时对账，双写进 HIS 病案。
         重复回写有对外副作用，宁可这轮不做。
      2. 单轮设截止时间——单条回写可能很慢，跑满会让锁中途过期、另一 worker
         并发重投同一批。现在到点不再开新条目，且互斥锁 TTL 远大于单轮最坏耗时。

    2026-12-04 修「对账频率是设计值两倍」（生产日志：同一份失败病历 2.5~4 分钟
    就重投一次，5 次上限约 15 分钟耗尽，设计意图约 25 分钟）：
      根因：旧实现锁 TTL 270s，且**每轮结束立即 release_lock**。锁只在「正在跑」
      期间互斥，不管「这个周期跑没跑过」。两个 worker 各自 sleep(300)、相位错开
      （如 A 在 0/300/600s、B 在 150/450/750s 醒来）时，A 跑完释放，B 醒来照样
      抢到——每 300s 实际跑两轮，间隔约 150s。
      修法：锁 TTL 改为整个周期且不释放，锁从「互斥锁」变成「周期闸」。
      二次修订（同日）：周期闸兼做互斥锁余量不足，拆成闸门键 + 互斥锁两个键，
      见 _run_round_if_due。
    """
    while True:
        try:
            await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)
            await _run_round_if_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("his_wb.reconcile: 对账轮异常，下一周期重试")
