"""回写结果落库（his_adapter/writeback_persist.py）

2026-12-04 从 writeback_sender.py（448 行超标）拆出，落库逻辑不变，新增两点：
  - extra：把本次报文的 visit_id / record_type 一并记进文书条目，供 refresh_failed
    只补刷新时取「同原报文」的 visit_id（见 writeback_refresh_only.py）；
  - version_no：本次结果对应的文书版本记进条目；旧版本的结果不覆盖新版本的状态
    （条目里已有更大的 version_no 时整次跳过，只记日志）。
"""
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.his_adapter.writeback_result import WritebackResult

logger = logging.getLogger(__name__)


async def _persist_writeback_status(
    db: AsyncSession, encounter_id: str, result: WritebackResult,
    record_key: Optional[str] = None, extra: Optional[dict] = None,
    version_no: Optional[int] = None,
) -> None:
    """把回写结果写进 encounter.his_external_ref（失败只记日志不影响返回）。

    双落点（2026-08-29 粒度下沉）：
      - writeback：最近一次回写摘要（叫号队列 UI 兼容展示）
      - writeback_records[record_key]：该文书自己的状态 + 对账计数。
        对账计数保留/清零逻辑与 2026-08-13 复检修复一致，只是下沉到文书级。

    Args:
        extra: 额外写进文书条目的字段（如 visit_id / record_type），None 不写；
               本次没给的旧字段会从上一版条目保留下来。
        version_no: 本次结果对应的 RecordVersion.version_no；None=未知（不写进条目，
               只补刷新会因此退回整份回写，属安全侧）。
    """
    from app.models.encounter import Encounter

    try:
        # 行锁（2026-08-29 第八轮回归修复）：手动重试一次点击 spawn N 条
        # dispatch、叠加签发钩子/对账重投三源并发时，无锁的"读旧快照→整体
        # 覆写"会互相抹掉对方刚写的文书条目（丢 success 则白费重推，丢
        # failure 则队列红标消失一轮）。与全仓 JSONB 读改写口径统一 for update。
        encounter = await db.get(Encounter, encounter_id, with_for_update=True)
        if encounter is None or not encounter.his_external_ref:
            return
        entry = {
            "status": result.status,
            "ok": result.ok,
            "message": result.message,
            "his_doc_id": result.his_doc_id,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        # 接诊级摘要：承接旧对账字段（历史兼容；新对账走文书级计数）
        prev_wb = (encounter.his_external_ref.get("writeback") or {})
        new_wb = dict(entry)
        for keep in ("reconcile_attempts", "reconcile_exhausted"):
            if keep in prev_wb:
                new_wb[keep] = prev_wb[keep]
        if result.ok:
            new_wb.pop("reconcile_attempts", None)
            new_wb.pop("reconcile_exhausted", None)

        # 文书级状态：各文书互不干扰，后一份的成功不再掩盖前一份的失败
        wbr = dict(encounter.his_external_ref.get("writeback_records") or {})
        if record_key:
            prev_entry = dict(wbr.get(record_key) or {})
            prev_ver = prev_entry.get("version_no")
            if version_no is not None and prev_ver is not None and version_no < prev_ver:
                # 旧版本的结果慢返回（如修订前那次的补刷新/对账重投）：条目已记着更新
                # 版本的状态，覆盖会把新版本的失败抹成 success、或把成功改回失败。
                # 接诊级摘要同样不动——本次结果已不代表这份文书的现状。
                logger.warning("his_wb.persist: 旧版本结果不覆盖新版本状态 encounter=%s "
                               "record=%s 本次版本=%s 条目版本=%s 本次状态=%s",
                               encounter_id, record_key, version_no, prev_ver, result.status)
                await db.rollback()  # 释放 for update 行锁
                return
            new_entry = dict(entry)
            if version_no is not None:
                new_entry["version_no"] = version_no
            # 报文标识：本次没给（如正文投影失败）就沿用上一版
            for keep in ("visit_id", "record_type"):
                if new_entry.get(keep) is None and prev_entry.get(keep) is not None:
                    new_entry[keep] = prev_entry[keep]
            new_entry.update(extra or {})
            for keep in ("reconcile_attempts", "reconcile_exhausted"):
                if keep in prev_entry:
                    new_entry[keep] = prev_entry[keep]
            # 回写成功即对账结束：清零该文书的计数
            if result.ok:
                new_entry.pop("reconcile_attempts", None)
                new_entry.pop("reconcile_exhausted", None)
            wbr[record_key] = new_entry

        # JSONB 整体重赋值才会被 SQLAlchemy 侦测为脏（未挂 MutableDict）
        encounter.his_external_ref = {
            **encounter.his_external_ref,
            "writeback": new_wb,
            "writeback_records": wbr,
        }
        await db.commit()
    except Exception:
        logger.exception("his_wb.persist: 回写状态落库失败 encounter=%s", encounter_id)
