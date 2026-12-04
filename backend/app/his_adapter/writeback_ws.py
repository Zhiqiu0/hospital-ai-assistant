"""回写 WebSocket 通道（his_adapter/writeback_ws.py，方案 B，本期实际通道）

2026-12-04 从 writeback_sender._send_via_ws 拆出（原文件 448 行超标），并新增：
  - 写入 ack code=40901（HIS 已签名定稿拒收）→ his_finalized，不当 write_failed；
  - refresh_via_ws：只补发 record_refresh（refresh_failed 的补救不再重发整份病历）。

ack 超时重发由 ws_manager 负责（10s×3，规范 7.4）；耗尽或断线抛 ConnectionError。
方案 B 凭证只有一套：双向均用 his_inbound_app_id/secret 签名。
"""
import logging
from typing import Optional

from app.config import settings
from app.his_adapter import ws_protocol as wp
from app.his_adapter.writeback_result import WritebackResult, _coerce_code, finalized_result
from app.his_adapter.ws_manager import his_ws_manager

logger = logging.getLogger(__name__)


async def refresh_via_ws(
    visit_id: str, target: str, his_doc_id: Optional[str],
) -> WritebackResult:
    """发一条 record_refresh 并等 ack（写入成功后的第二步，或单独补发）。

    payload 只有 visit_id + target（target 直接用 record_type，不再硬拼 "_record"
    后缀，2026-08-14 第六轮审计）。结果恒带 his_doc_id：补发时沿用落库的旧值。
    """
    aid, secret = settings.his_inbound_app_id, settings.his_inbound_app_secret
    refresh_payload = {"visit_id": visit_id, "target": target}
    try:
        # prefer_visit：优先发回该就诊的接诊来源诊室（那台诊室才需要刷新界面）
        rack = await his_ws_manager.send_with_ack(
            wp.MSG_REFRESH, refresh_payload, aid, secret, prefer_visit=visit_id)
    except ConnectionError as exc:
        logger.error("his_writeback.ws: 刷新发送失败 visit_id=%s doc=%s err=%s",
                     visit_id, his_doc_id, exc)
        return WritebackResult(
            ok=False, status="refresh_failed",
            message=f"刷新 WS 发送失败：{exc}", his_doc_id=his_doc_id,
        )
    if _coerce_code(rack.get("code", -1)) != 0:
        logger.error("his_writeback.ws: 刷新被拒 visit_id=%s doc=%s code=%s",
                     visit_id, his_doc_id, rack.get("code"))
        return WritebackResult(
            ok=False, status="refresh_failed",
            message=f"刷新 HIS 返回 code={rack.get('code')}", his_doc_id=his_doc_id,
        )
    return WritebackResult(ok=True, status="success", his_doc_id=his_doc_id)


async def send_via_ws(payload: dict) -> WritebackResult:
    """方案 B：经 HIS 长连接下发回写（写入 + 刷新），以 ack 的 code 判定成败。"""
    aid, secret = settings.his_inbound_app_id, settings.his_inbound_app_secret

    # 1. 写入（prefer_visit：优先发回该就诊的接诊来源诊室，见 ws_manager 路由规则）
    try:
        ack = await his_ws_manager.send_with_ack(
            wp.MSG_WRITEBACK, payload, aid, secret, prefer_visit=payload["visit_id"])
    except ConnectionError as exc:
        logger.error("his_writeback.ws: 写入发送失败 visit_id=%s type=%s err=%s",
                     payload.get("visit_id"), payload.get("record_type"), exc)
        return WritebackResult(ok=False, status="write_failed", message=f"WS 发送失败：{exc}")
    code = _coerce_code(ack.get("code", -1))  # 与 HTTP 通道同口径，见 _coerce_code
    if code == wp.CODE_HIS_FINALIZED:
        # 已签名定稿拒收（2026-12-04 与厂商约定）：医生已在 HIS 定稿，HIS 不覆盖。
        # 不是故障：不进 error 告警、对账不重投，也不再发刷新（没写入就没什么可刷）。
        logger.warning("his_writeback.ws: HIS 已定稿拒收 visit_id=%s type=%s msg=%s",
                       payload.get("visit_id"), payload.get("record_type"),
                       ack.get("message", ""))
        return finalized_result(str(ack.get("message") or ""))
    if code != 0:
        # 拒绝类失败进 error.log（2026-09-23 日志审计补，同 HTTP 通道口径）
        logger.error("his_writeback.ws: 写入被拒 visit_id=%s type=%s code=%s msg=%s",
                     payload.get("visit_id"), payload.get("record_type"),
                     code, ack.get("message", ""))
        return WritebackResult(
            ok=False, status="write_failed",
            message=f"HIS 返回 code={code} {ack.get('message', '')}",
        )
    data = ack.get("data") or {}
    his_doc_id = data.get("record_id") or data.get("doc_id") or data.get("id")

    # 2. 刷新（与 HTTP 通道语义一致：写入成功后必须刷新，失败标记 refresh_failed）
    return await refresh_via_ws(payload["visit_id"], payload["record_type"], his_doc_id)
