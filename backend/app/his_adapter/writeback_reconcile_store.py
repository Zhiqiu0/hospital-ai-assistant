"""回写对账——候选筛选与计数落库（his_adapter/writeback_reconcile_store.py）

2026-12-04 从 writeback_reconcile.py（297 行超过服务文件 250 行上限）机械拆出，
行为不变（仅补充 his_finalized 不在重投集合里的说明）：
  - _RETRYABLE_STATUSES / _entry_key / _find_candidates：挑出需要重投的 (接诊, 文书)
  - _reset_reconcile_attempts / _mark_reconcile        ：文书级对账计数读改写
writeback_reconcile 再导出这些名字，`from ...writeback_reconcile import _find_candidates`
等旧用法照旧。
"""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.encounter import Encounter
from app.models.medical_record import MedicalRecord

RECONCILE_WINDOW_DAYS = 3          # 只对账最近 3 天内**签发**的病历（更早的失败已人工介入）
SCAN_LIMIT = 200                   # 单轮最多处理条数，防一次扫太多


# 视为「回写未成功、需重投」的状态；success 是成功，skipped 是 WS/HTTP 都不在线
# （连接恢复后应重投，故也纳入对账）。refresh_failed 也在内，但重投时只补发刷新
# （见 writeback_reconcile.reconcile_once）。
# his_finalized（HIS 已签名定稿、回 40901 拒收，2026-12-04）**有意不在内**：
# 那是医生在 HIS 里的主动决定，不是故障——重投只会再被拒一次，也不该计入
# exhausted 触发「需人工处理」告警。
_RETRYABLE_STATUSES = {"skipped", "write_failed", "refresh_failed", "error"}


def _entry_key(rec: MedicalRecord) -> str:
    """文书级状态键（与 writeback_sender._record_key 同构）：record_type:record_no。"""
    return "{}:{}".format(
        rec.record_type or "",
        rec.record_no if rec.record_no is not None else "0",
    )


async def _find_candidates(db: AsyncSession) -> list[tuple[Encounter, MedicalRecord]]:
    """找出「已签发 + HIS 来源 + 该文书回写未成功且未耗尽」的 (接诊, 文书) 对。

    2026-08-29 粒度下沉：此前按接诊级 writeback.status 精筛，住院多文书时
    后一份的 success 覆盖前一份的失败，漏推的文书永远不会成为候选。
    现在逐份文书看 writeback_records[key]：缺失（从未推过/旧数据）或状态
    属可重试集且未耗尽，就把这份文书列为重投对象。旧接诊级状态只做展示，
    不再参与对账判定。（存量已成功的文书缺 per-record 键会被重推一次——
    回写按规范 §2.5 幂等覆盖，多推无害，还能顺带补上历史漏推。）

    JSONB 明细在 Python 侧过滤（SQLite 测试库不支持 .astext；生产候选量小）。
    """
    window_start = datetime.now() - timedelta(days=RECONCILE_WINDOW_DAYS)

    # 窗口卡在**病历签发时间**上，不是接诊开始时间（2026-08-14 第六轮审计修复）。
    #
    # 原先条件是 `Encounter.visited_at >= window_start`——接诊**开始**于 3 天内。
    # 门急诊当天接诊当天签发，两者差不多；但住院一次接诊长达十几天，
    # 病人第 5 天签发的病程，接诊早已在窗口外 → 对账根本扫不到它，
    # 回写失败后**永远不重投、也不告警**，而这正是对账存在的意义。
    # 回写该不该重投，取决于病历什么时候签发的，与接诊什么时候开始无关。
    submitted_enc_ids = select(MedicalRecord.encounter_id).where(
        MedicalRecord.status == "submitted",
        MedicalRecord.submitted_at >= window_start,
    )
    rows = (await db.execute(
        select(Encounter).where(
            Encounter.his_external_ref.isnot(None),
            Encounter.status != "cancelled",
            Encounter.id.in_(submitted_enc_ids),
        # LIMIT 不能加在这里（2026-08-13 第五轮审计修复）：粗筛只按"HIS 来源 +
        # 近窗口 + 有已签发病历"取，真正的"回写未成功"判定在下面的 Python 精筛。
        # 把 200 条上限压在精筛之前，等于按接诊时间截断——高峰期前 200 条里可能
        # 全是已回写成功的，真正需要重投的排在后面，永远轮不到，病历静默漏回写。
        # 改为按时间倒序多取一些，精筛后再截断。
        ).order_by(Encounter.visited_at.desc()).limit(SCAN_LIMIT * 10)
    )).scalars().all()

    his_encs = {enc.id: enc for enc in rows
                if (enc.his_external_ref or {}).get("source") == "admit_push"}
    if not his_encs:
        return []
    # 该批接诊的全部已签发文书（窗口内签发的才需要对账）
    recs = (await db.execute(
        select(MedicalRecord).where(
            MedicalRecord.encounter_id.in_(list(his_encs)),
            MedicalRecord.status == "submitted",
            MedicalRecord.submitted_at >= window_start,
        ).order_by(MedicalRecord.submitted_at.desc())
    )).scalars().all()

    candidates: list[tuple[Encounter, MedicalRecord]] = []
    for rec in recs:
        enc = his_encs[rec.encounter_id]
        wbr = (enc.his_external_ref or {}).get("writeback_records") or {}
        entry = wbr.get(_entry_key(rec)) or {}
        if entry.get("reconcile_exhausted"):
            continue
        status = entry.get("status")
        if status is None or status in _RETRYABLE_STATUSES:
            candidates.append((enc, rec))
        elif _stale_success(entry, rec):
            # 兜底（2026-12-04 合并审查）：管理员修订后若重推一条状态都没落下（进程被杀、
            # 未捕获异常等），条目会停在「旧版本 + success」，HIS 里留着修订前的病历且永远
            # 没人补。条目记着回写时的版本号，落后于文书当前版本就整份重投。
            candidates.append((enc, rec))
        if len(candidates) >= SCAN_LIMIT:
            break   # 精筛后才截断，保证拿到的都是真正需要重投的
    return candidates


def _stale_success(entry: dict, rec: MedicalRecord) -> bool:
    """条目是 success 但记录的版本号落后于文书当前版本 → 需整份重投。

    只认明确记了 version_no 的条目：上线前的旧条目没有版本号，无从比较，
    不能据此把历史成功病历全部重推一遍。his_finalized 不在此列——HIS 已定稿就不覆盖。
    """
    if entry.get("status") != "success":
        return False
    sent = entry.get("version_no")
    current = getattr(rec, "current_version", None)
    return isinstance(sent, int) and isinstance(current, int) and sent < current


async def _reset_reconcile_attempts(
    db: AsyncSession, encounter_id: str, key: str,
) -> None:
    """把该文书的重投计数清零（HIS 整体离线：告警但不放弃，等对方恢复继续重试）。"""
    # 行锁与 sender 落库口径统一（2026-08-29 第九轮）：防并发读改写抹条目
    enc = await db.get(Encounter, encounter_id, with_for_update=True)
    if enc is None:
        return
    ref = dict(enc.his_external_ref or {})
    wbr = dict(ref.get("writeback_records") or {})
    entry = dict(wbr.get(key) or {})
    entry["reconcile_attempts"] = 0
    wbr[key] = entry
    ref["writeback_records"] = wbr
    enc.his_external_ref = ref
    await db.commit()


async def _mark_reconcile(
    db: AsyncSession, encounter_id: str, key: str, *, exhausted: bool,
) -> None:
    """累加该文书的重投次数；exhausted=True 标记放弃（JSONB 整体重赋值才被侦测为脏）。"""
    # 行锁同上（2026-08-29 第九轮）
    enc = await db.get(Encounter, encounter_id, with_for_update=True)
    if enc is None or not enc.his_external_ref:
        return
    ref = dict(enc.his_external_ref)
    wbr = dict(ref.get("writeback_records") or {})
    entry = dict(wbr.get(key) or {})
    entry["reconcile_attempts"] = int(entry.get("reconcile_attempts") or 0) + 1
    if exhausted:
        entry["reconcile_exhausted"] = True
    wbr[key] = entry
    ref["writeback_records"] = wbr
    enc.his_external_ref = ref
    await db.commit()
