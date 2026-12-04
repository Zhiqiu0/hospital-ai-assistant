"""对账频率：全局（跨 worker）每 5 分钟最多一轮（2026-12-04 修「频率翻倍」）。

根因回顾：旧实现锁 TTL 270s 且每轮结束立即 release_lock。两个 worker 各自
sleep(300)、相位错开时，A 跑完释放、B 醒来照样抢到——每 300s 跑两轮。
修法：锁 TTL = 周期且不释放，锁成为「周期闸」。这里用假时钟 + 假 Redis
（SET NX EX 语义）模拟两个 worker 的调度，验证节流与既有安全性质。

2026-12-04 二次修订：「周期闸」兼做互斥锁时余量不足——单条最坏可超 120s，
300s 的闸会在处理途中过期，另一 worker 并发重投同一条。现拆成两个键：
闸门键（SET NX EX 300，不释放，只管频率）+ 互斥锁（TTL 1800，本轮结束释放，
沿用旧键名 his:wb:reconcile:lock，滚动发版时与老代码互斥）。
"""
import asyncio

import pytest

from app.his_adapter import writeback_reconcile as wr


class FakeRedisLock:
    """按假时钟实现 SET NX EX 的锁替身；available=False 模拟 Redis 不可用。"""

    def __init__(self, clock: list):
        self.clock = clock            # clock[0] 为当前时刻（秒）
        self.store: dict = {}         # key → (token, 过期时刻)
        self.released: list = []      # 被释放的键（按释放顺序）
        self.available = True

    async def acquire_lock(self, key, *, ttl=5, fail_open=True):
        if not self.available:
            return "fallback" if fail_open else None
        cur = self.store.get(key)
        if cur and cur[1] > self.clock[0]:
            return None
        token = f"t{self.clock[0]}"
        self.store[key] = (token, self.clock[0] + ttl)
        return token

    async def release_lock(self, key, token):
        self.released.append(key)
        if self.store.get(key, (None,))[0] == token:
            self.store.pop(key)
        return True


@pytest.fixture
def sim(monkeypatch):
    """装好假时钟、假锁、假 reconcile_once（每轮耗时 runtime 秒，记录开跑时刻）。"""
    from app.services.redis_cache import redis_cache

    clock = [0.0]
    lock = FakeRedisLock(clock)
    monkeypatch.setattr(redis_cache, "acquire_lock", lock.acquire_lock)
    monkeypatch.setattr(redis_cache, "release_lock", lock.release_lock)
    starts: list[float] = []
    deadlines: list[float] = []
    runtime = [5.0]

    async def fake_round(deadline=None):
        starts.append(clock[0])
        deadlines.append(deadline - asyncio.get_running_loop().time())
        clock[0] += runtime[0]
        return 0

    monkeypatch.setattr(wr, "reconcile_once", fake_round)
    return clock, lock, starts, deadlines, runtime


async def _simulate(clock, phases, horizon, interval):
    """两个 worker 按 reconcile_loop 的节奏（醒来 → 抢闸 → 跑 → 再睡 interval）推进到 horizon。"""
    next_wake = [p + interval for p in phases]
    while min(next_wake) < horizon:
        i = next_wake.index(min(next_wake))
        clock[0] = max(clock[0], next_wake[i])
        await wr._run_round_if_due()
        next_wake[i] = clock[0] + interval


@pytest.mark.asyncio
@pytest.mark.parametrize("phase_b", [1, 60, 150, 299])
async def test_两worker相位错开_每周期最多一轮(sim, phase_b):
    clock, lock, starts, _dl, _rt = sim
    await _simulate(clock, [0, phase_b], horizon=3600, interval=wr.RECONCILE_INTERVAL_SECONDS)
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert gaps and min(gaps) >= wr.RECONCILE_INTERVAL_SECONDS, (
        f"相位差 {phase_b}s 时两轮间隔只有 {min(gaps)}s——又回到一周期两轮了")
    assert len(starts) <= 3600 // wr.RECONCILE_INTERVAL_SECONDS
    # 也不能因为互相让而饿死：一小时至少跑满 10 轮（每轮另有 5s 耗时漂移）
    assert len(starts) >= 10
    assert wr.RECONCILE_GATE_KEY not in lock.released, "闸门不能提前释放，否则节流失效"
    # 互斥锁每次尝试结束都释放（不再兼做闸门），模拟结束时不残留
    assert lock.released.count(wr.RECONCILE_LOCK_KEY) >= len(starts)
    assert wr.RECONCILE_LOCK_KEY not in lock.store


# 单条回写最坏耗时上界（秒）：HTTP 写入+刷新约 186s；WS 多条半死连接逐条换线，
# 每条消息 40s，按 4 条连接 × 2 条消息估 320s。取 600s 作保守上界。
_WORST_SINGLE_ITEM_SECONDS = 600


@pytest.mark.asyncio
async def test_单轮截止时间加单条最坏耗时仍早于互斥锁过期(sim):
    """到截止时间不再开新条目；截止时间 + 单条最坏耗时 仍远小于互斥锁 TTL，锁不会中途过期。"""
    clock, _lock, _starts, deadlines, _rt = sim
    assert await wr._run_round_if_due() is True
    assert deadlines[0] == pytest.approx(wr.ROUND_BUDGET_SECONDS, abs=1)
    assert wr.ROUND_BUDGET_SECONDS + _WORST_SINGLE_ITEM_SECONDS < wr.LOCK_TTL_SECONDS
    # 截止时间也不晚于一个周期：正常情况下本轮在下个闸门放行前收工
    assert wr.ROUND_BUDGET_SECONDS < wr.RECONCILE_INTERVAL_SECONDS


@pytest.mark.asyncio
async def test_单轮跑400秒时另一worker不会并发进入(sim, monkeypatch):
    """复现：旧实现闸=锁、TTL 300s，单轮跑到 310s 时锁已过期，另一 worker 并发进入重投同一批。"""
    clock, lock, starts, _dl, _rt = sim
    proceed = asyncio.Event()
    inside: list[int] = []          # 当前在 reconcile_once 里的 worker 数（记录峰值）
    active = [0]

    async def slow_round(deadline=None):
        starts.append(clock[0])
        active[0] += 1
        inside.append(active[0])
        await proceed.wait()        # 卡住，模拟单轮耗时很长
        active[0] -= 1
        return 0

    monkeypatch.setattr(wr, "reconcile_once", slow_round)
    task_a = asyncio.create_task(wr._run_round_if_due())   # worker A 在 t=0 开跑
    await asyncio.sleep(0)
    assert starts == [0.0]
    clock[0] = 310                  # 闸门（300s）已过期，A 仍在跑
    # 限时 1s：若 B 真的并发进入了，它会卡在 slow_round 里，超时即判失败（不让用例挂死）
    try:
        b_ran = await asyncio.wait_for(wr._run_round_if_due(), timeout=1)
    except asyncio.TimeoutError:
        b_ran = "并发进入并卡在处理中"
    assert b_ran is False, "A 还没跑完，B 不得并发进入"
    clock[0] = 400
    proceed.set()
    assert await task_a is True     # A 在 400s 收工并释放互斥锁
    assert max(inside) == 1
    assert wr.RECONCILE_LOCK_KEY in lock.released
    clock[0] = 610                  # 下个周期：B 正常接手
    assert await wr._run_round_if_due() is True
    assert len(starts) == 2


@pytest.mark.asyncio
async def test_老代码持旧锁键时新代码不并发(sim):
    """滚动发版新旧共存：老代码抢的是 his:wb:reconcile:lock（TTL 300、不释放），新代码必须让路。"""
    clock, lock, starts, _dl, _rt = sim
    assert await lock.acquire_lock(wr.RECONCILE_LOCK_KEY, ttl=300, fail_open=False)
    clock[0] = 100
    assert await wr._run_round_if_due() is False
    assert starts == []
    # 新代码本轮没跑成：不能白白占掉闸门，否则老锁到期后还要再空等一个周期
    assert wr.RECONCILE_GATE_KEY not in lock.store


@pytest.mark.asyncio
async def test_Redis不可用时本轮不做(sim):
    """既有安全性质：fail_open=False，Redis 挂了宁可不做也不让两个 worker 并发双写。"""
    _clock, lock, starts, _dl, _rt = sim
    lock.available = False
    assert await wr._run_round_if_due() is False
    assert starts == []


@pytest.mark.asyncio
async def test_同周期跑过后别的worker被闸门挡住_下周期接手(sim):
    clock, lock, starts, _dl, _rt = sim
    assert await wr._run_round_if_due() is True      # worker A 跑完
    clock[0] = 200
    assert await wr._run_round_if_due() is False     # 同一周期内 B 被闸门挡
    clock[0] = wr.RECONCILE_INTERVAL_SECONDS + 1
    assert await wr._run_round_if_due() is True      # 闸到期，B 接手
    assert len(starts) == 2


@pytest.mark.asyncio
async def test_持锁worker崩溃_互斥锁到期后自愈(sim):
    """A 抢到互斥锁与闸门后进程崩溃（锁没释放）：锁到期前没人能进，到期后自动恢复。"""
    clock, lock, starts, _dl, _rt = sim
    assert await lock.acquire_lock(wr.RECONCILE_LOCK_KEY, ttl=wr.LOCK_TTL_SECONDS, fail_open=False)
    assert await lock.acquire_lock(wr.RECONCILE_GATE_KEY, ttl=wr.GATE_TTL_SECONDS, fail_open=False)
    clock[0] = wr.RECONCILE_INTERVAL_SECONDS + 1
    assert await wr._run_round_if_due() is False     # 锁还在：宁可不做也不并发
    clock[0] = wr.LOCK_TTL_SECONDS + 1
    assert await wr._run_round_if_due() is True      # 锁到期自愈
    assert len(starts) == 1


@pytest.mark.asyncio
async def test_单轮异常也释放互斥锁(sim, monkeypatch):
    clock, lock, starts, _dl, _rt = sim

    async def boom(deadline=None):
        raise RuntimeError("模拟单轮异常")

    monkeypatch.setattr(wr, "reconcile_once", boom)
    with pytest.raises(RuntimeError):
        await wr._run_round_if_due()
    assert wr.RECONCILE_LOCK_KEY not in lock.store, "异常后互斥锁必须释放，否则卡死 1800s"


@pytest.mark.asyncio
async def test_reconcile_loop每次醒来都走闸(monkeypatch):
    """循环本体只负责「睡一个周期 → 尝试过闸」，异常不终止循环。"""
    calls = []
    real_sleep = asyncio.sleep

    async def fake_gate():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("模拟单轮异常")
        if len(calls) >= 3:
            raise asyncio.CancelledError
        return True

    async def fast_sleep(_s):
        await real_sleep(0)

    monkeypatch.setattr(wr, "_run_round_if_due", fake_gate)
    monkeypatch.setattr(wr.asyncio, "sleep", fast_sleep)
    with pytest.raises(asyncio.CancelledError):
        await wr.reconcile_loop()
    assert len(calls) == 3
