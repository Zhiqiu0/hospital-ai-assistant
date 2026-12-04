"""对账频率：全局（跨 worker）每 5 分钟最多一轮（2026-12-04 修「频率翻倍」）。

根因回顾：旧实现锁 TTL 270s 且每轮结束立即 release_lock。两个 worker 各自
sleep(300)、相位错开时，A 跑完释放、B 醒来照样抢到——每 300s 跑两轮。
修法：锁 TTL = 周期且不释放，锁成为「周期闸」。这里用假时钟 + 假 Redis
（SET NX EX 语义）模拟两个 worker 的调度，验证节流与既有安全性质。
"""
import asyncio

import pytest

from app.his_adapter import writeback_reconcile as wr


class FakeRedisLock:
    """按假时钟实现 SET NX EX 的锁替身；available=False 模拟 Redis 不可用。"""

    def __init__(self, clock: list):
        self.clock = clock            # clock[0] 为当前时刻（秒）
        self.store: dict = {}         # key → (token, 过期时刻)
        self.released = 0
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
        self.released += 1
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
    assert lock.released == 0, "闸不能提前释放，否则节流失效"


@pytest.mark.asyncio
async def test_单轮截止时间早于闸过期(sim):
    """既有安全性质：到截止时间收工，闸（锁）绝不会在处理途中过期。"""
    clock, _lock, _starts, deadlines, _rt = sim
    assert await wr._run_round_if_due() is True
    assert deadlines[0] == pytest.approx(
        wr.LOCK_TTL_SECONDS - wr.ROUND_DEADLINE_MARGIN_SECONDS, abs=1)
    assert deadlines[0] < wr.LOCK_TTL_SECONDS


@pytest.mark.asyncio
async def test_Redis不可用时本轮不做(sim):
    """既有安全性质：fail_open=False，Redis 挂了宁可不做也不让两个 worker 并发双写。"""
    _clock, lock, starts, _dl, _rt = sim
    lock.available = False
    assert await wr._run_round_if_due() is False
    assert starts == []


@pytest.mark.asyncio
async def test_持闸worker崩溃_下个周期别的worker接手(sim):
    clock, lock, starts, _dl, _rt = sim
    assert await wr._run_round_if_due() is True      # worker A 跑完（随后假设崩溃）
    clock[0] = 200
    assert await wr._run_round_if_due() is False     # 同一周期内 B 被挡
    clock[0] = wr.RECONCILE_INTERVAL_SECONDS + 1
    assert await wr._run_round_if_due() is True      # 闸到期，B 接手
    assert len(starts) == 2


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
