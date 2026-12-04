"""refresh_failed 的补救：只补发刷新，不重发整份病历（his_adapter/writeback_refresh_only.py）

2026-12-04 新增。背景：写入已成功（HIS 回了 code=0）、只是 record_refresh 没收到
ack 时状态是 refresh_failed，此前对账/手动重试会把**整份病历**再 record_writeback
一遍——这是「覆盖 HIS 已定稿病历」的主要风险来源，也是无意义的重复写入。
现在只补发 record_refresh（target=record_type，visit_id 同原报文），成功后改
success 并保留原 his_doc_id。

拿不到补刷新所需信息（文书/接诊不存在、visit_id 为空）或文书状态已不是
refresh_failed（期间又有整份回写改了状态）时，退回整份回写并记日志说明。

版本核对（2026-12-04）：条目里记着上次写进 HIS 的版本号（version_no）。文书处于
refresh_failed 时若被管理员修订（新版本入库）而修订重推没落下状态，只补刷新会把
状态改成 success、HIS 里却留着旧版本。所以只补刷新前必须确认 条目版本 == 文书
current_version；不等、或是本功能上线前的旧条目（没有 version_no，视为未知），
一律退回整份回写（安全侧）。
"""
import logging
from typing import Optional

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.his_adapter.writeback_http import refresh_via_http
from app.his_adapter.writeback_persist import _persist_writeback_status
from app.his_adapter.writeback_result import WritebackResult
from app.his_adapter.writeback_ws import refresh_via_ws
from app.his_adapter.ws_manager import his_ws_manager

logger = logging.getLogger(__name__)


async def _send_refresh(
    visit_id: str, target: str, record_no, his_doc_id: Optional[str],
    client: Optional[httpx.AsyncClient],
) -> WritebackResult:
    """按与整份回写相同的通道优先级补发刷新：WS 在线 → WS；否则 HTTP；都没有 → 失败。

    都没有时仍判 refresh_failed（而不是 skipped）：skipped 在对账里会被当成
    「从没送达」走整份重投，正好违背本模块「已写入的不再重写」的初衷。
    """
    if his_ws_manager.has_connection():
        return await refresh_via_ws(visit_id, target, his_doc_id)
    if settings.his_writeback_url:
        return await refresh_via_http(visit_id, target, record_no, his_doc_id, client)
    return WritebackResult(
        ok=False, status="refresh_failed", his_doc_id=his_doc_id,
        message="刷新未送达：WS 未连接且未配置 HTTP 回写地址",
    )


async def send_refresh_only(
    db: AsyncSession, encounter_id: str, record_id: Optional[str],
    client: Optional[httpx.AsyncClient] = None,
) -> WritebackResult:
    """对一份 refresh_failed 的文书只补发刷新，并把结果落库。

    Args:
        db:           异步会话
        encounter_id: 接诊 ID
        record_id:    要补刷新的那份文书（MedicalRecord.id）
        client:       可注入的 httpx 客户端（测试用）

    Returns:
        WritebackResult（成功为 success，his_doc_id 沿用写入时 HIS 给的文书号）
    """
    from app.his_adapter import writeback_sender  # 门面：整份回写退路（运行时取，便于打桩）
    from app.models.encounter import Encounter
    from app.models.medical_record import MedicalRecord

    enc = await db.get(Encounter, encounter_id)
    rec = await db.get(MedicalRecord, record_id) if record_id else None
    if enc is None or rec is None or rec.encounter_id != encounter_id:
        logger.warning("his_writeback.refresh_only: 找不到接诊/文书，退回整份回写 "
                       "encounter=%s record_id=%s", encounter_id, record_id)
        return await writeback_sender.send_writeback(
            db, encounter_id, record_id=record_id, client=client)

    # 文书级状态键（与 writeback_sender._record_key / reconcile._entry_key 同构）
    key = "{}:{}".format(rec.record_type or "",
                         rec.record_no if rec.record_no is not None else "0")
    his_ref = enc.his_external_ref or {}
    entry = (his_ref.get("writeback_records") or {}).get(key) or {}
    status = entry.get("status")
    if status == "success":
        # 派发/扫描之后别的路径已经补成功：无事可做，也不再发任何消息
        logger.info("his_writeback.refresh_only: 文书已是 success，跳过 encounter=%s record=%s",
                    encounter_id, key)
        return WritebackResult(ok=True, status="success", his_doc_id=entry.get("his_doc_id"),
                               message="已回写成功，无需补发刷新", record_key=key)
    if status != "refresh_failed":
        # 期间有整份回写改了状态（如修订重推失败成 write_failed）：只刷新会把没写进去
        # 的病历误标成 success，必须按整份回写处理
        logger.info("his_writeback.refresh_only: 文书状态已变为 %s，改走整份回写 "
                    "encounter=%s record=%s", status, encounter_id, key)
        return await writeback_sender.send_writeback(
            db, encounter_id, record_id=record_id, client=client)

    # visit_id 取「原报文」里的值：每次回写都把它记进文书条目（writeback_persist 的 extra）。
    # 存量条目（本功能上线前写入的）没有这个字段，按 builder 的同一取值规则
    # （his_visit_no 优先，其次接诊 visit_no）推导。
    visit_id = entry.get("visit_id") or his_ref.get("his_visit_no") or enc.visit_no or ""
    target = entry.get("record_type") or rec.record_type or ""
    if not visit_id or not target:
        logger.warning("his_writeback.refresh_only: 缺 visit_id/record_type 无法只补刷新，"
                       "退回整份回写 encounter=%s record=%s", encounter_id, key)
        return await writeback_sender.send_writeback(
            db, encounter_id, record_id=record_id, client=client)

    entry_ver = entry.get("version_no")
    if entry_ver is None or entry_ver != rec.current_version:
        # HIS 收到的不是（或无法确认是）当前版本：只刷新会让旧版本冒充成功
        logger.info("his_writeback.refresh_only: 条目版本 %s ≠ 文书当前版本 %s，改走整份回写 "
                    "encounter=%s record=%s", entry_ver, rec.current_version, encounter_id, key)
        return await writeback_sender.send_writeback(
            db, encounter_id, record_id=record_id, client=client)

    his_doc_id = entry.get("his_doc_id")
    # 连接池护栏（同 send_writeback）：等 ack 最长数十秒，期间不占 asyncpg 连接
    await db.commit()
    logger.info("his_writeback.refresh_only: 只补发刷新 encounter=%s record=%s visit_id=%s",
                encounter_id, key, visit_id)
    result = await _send_refresh(visit_id, target, rec.record_no, his_doc_id, client)
    # 本次刷新针对的仍是条目里那个版本：带上它，期间若有新版本状态落库则不被覆盖
    await _persist_writeback_status(db, encounter_id, result, key,
                                    extra={"visit_id": visit_id, "record_type": target},
                                    version_no=entry_ver)
    result.record_key = key  # 供派发事件带给前端（按文书去重通知）
    return result
