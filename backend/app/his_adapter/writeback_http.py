"""回写 HTTP 回落通道——业务流程（his_adapter/writeback_http.py，方案 A）

2026-12-04 从 writeback_sender._send_payload 拆出（原文件 448 行超标），并新增：
  - HIS 信封 code=40901（已签名定稿拒收）→ his_finalized，不当 write_failed；
  - refresh_via_http：只补发刷新（refresh_failed 的补救不再重发整份病历）。
传输细节（签名头 / 重试 / 信封解析）在 writeback_http_transport.py。
"""
import json
import logging
from typing import Optional

import httpx

from app.config import settings
from app.his_adapter import ws_protocol as wp
from app.his_adapter.writeback_http_transport import _envelope_code, _post_with_retry
from app.his_adapter.writeback_result import WritebackResult, finalized_result

logger = logging.getLogger(__name__)


def _http_req_id(visit_id, record_type, record_no) -> str:
    """确定性幂等键：wb-{visit_id}-{record_type}-{record_no}（2026-08-14 第八轮审计）。

    用规范 §2.5 定义的那三段拼，而不是随机 uuid：这样不仅本次调用的
    3 次重试同键，**几小时后对账任务的重投也是同一个键**——那才是重复
    写入的主要来源（MAX_RECONCILE_ATTEMPTS=5，每次都是全新 nonce）。
    只补刷新（refresh_via_http）也用同一个键加 :refresh 后缀，与整份回写时
    第二步发的刷新同键，HIS 能认出是同一次刷新的补发。
    """
    req_id = "wb-{}-{}-{}".format(
        visit_id or "", record_type or "",
        record_no if record_no is not None else "0",
    )
    # HTTP 头只收 ASCII（2026-08-29 第五轮审计）：visit_id 含中文/全角时
    # httpx 组头抛 UnicodeEncodeError——不是 HTTPError，会逃过重试分类与
    # 对账计数，5 分钟一轮无限重试永不触发耗尽告警。非 ASCII 字符转
    # 十六进制转义，键的确定性（同 visit_id 恒同键）不受影响。
    return req_id.encode("ascii", errors="backslashreplace").decode("ascii")


async def _http_refresh(
    client: httpx.AsyncClient, visit_id: str, target: str,
    req_id: str, his_doc_id: Optional[str],
) -> WritebackResult:
    """发一次刷新（写入已成功之后的第二步，或 refresh_failed 的单独补发）。

    刷新地址未配置则视为 HIS 自动刷新，直接判成功（与原行为一致）。
    返回的结果恒带 his_doc_id（写入阶段拿到的文书号，补发时沿用落库的旧值）。
    """
    if not settings.his_writeback_refresh_url:
        return WritebackResult(ok=True, status="success", his_doc_id=his_doc_id, http_status=200)
    # target 直接用 record_type（2026-08-14 第六轮审计修复）：
    # 原先硬拼 f"{record_type}_record"，门诊拼出 outpatient_record 尚可，
    # 住院则拼成 admission_note_record / course_record_record 这类非法值。
    # record_type 本身就是规范附录里与厂商对齐过的枚举
    # （outpatient/emergency/admission_note/course_record/discharge_record/
    # op_record...），直接下发最可靠。
    refresh_raw = json.dumps(
        {"visit_id": visit_id, "target": target},
        ensure_ascii=False, sort_keys=True,
    )
    try:
        rresp = await _post_with_retry(
            client, settings.his_writeback_refresh_url, refresh_raw,
            settings.his_writeback_max_retries,
            # 刷新是同一次回写的第二个动作，键上加后缀区分
            request_id=f"{req_id}:refresh",
        )
    except httpx.HTTPError as exc:
        # 刷新失败与写入失败要分开记：写入成功而刷新失败时，病历其实已经
        # 进了 HIS，只是对方界面没刷新——处置动作完全不同
        logger.error("his_writeback.http: 刷新网络异常 req=%s doc=%s err=%s",
                     req_id, his_doc_id, exc)
        return WritebackResult(
            ok=False, status="refresh_failed",
            message=f"刷新网络异常：{exc}", his_doc_id=his_doc_id,
        )
    if rresp.status_code != 200:
        logger.error("his_writeback.http: 刷新 HTTP 非 200 req=%s doc=%s status=%d",
                     req_id, his_doc_id, rresp.status_code)
        return WritebackResult(
            ok=False, status="refresh_failed",
            message=f"刷新 HTTP {rresp.status_code}", his_doc_id=his_doc_id,
        )
    # 刷新响应同样要解析信封 code（2026-09-10 出站异常面补缝）：
    # 原实现只看 HTTP 状态——厂商回 200 + {"code":500} 或网关塞回一页
    # HTML（联调期最常见的畸形响应），都被当成 success：对账不重投，
    # 我方全绿而 HIS 界面上病历没刷出来，正是"我推了你没显示"这类
    # 联调争议的来源。写入路径与 WS 通道两步都判 code，唯独这里漏了。
    rcode, rmsg, _rdata = _envelope_code(rresp)
    if rcode != 0:
        logger.error(
            "his_writeback.http: 刷新被拒 req=%s doc=%s code=%s msg=%s",
            req_id, his_doc_id, rcode, rmsg,
        )
        return WritebackResult(
            ok=False, status="refresh_failed",
            message=f"刷新返回 code={rcode} {rmsg}", his_doc_id=his_doc_id,
        )
    return WritebackResult(ok=True, status="success", his_doc_id=his_doc_id, http_status=200)


async def send_via_http(
    payload: dict, client: Optional[httpx.AsyncClient] = None,
) -> WritebackResult:
    """方案 A：HTTP POST 写入 + 刷新。调用方已确认 his_writeback_url 已配置。"""
    body_raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=settings.his_writeback_timeout_seconds)
    try:
        req_id = _http_req_id(payload.get("visit_id"), payload.get("record_type"),
                              payload.get("record_no"))
        # 1. 写入
        try:
            resp = await _post_with_retry(
                client, settings.his_writeback_url, body_raw,
                settings.his_writeback_max_retries, request_id=req_id,
            )
        except httpx.HTTPError as exc:
            # 回写失败必须进 error.log（2026-09-02 可观测性专项）：状态虽已落库，
            # 但运维排查的第一入口是 error.log，那里查不到就只能翻数据库。
            # req_id 里带着 visit_id/record_type/record_no，一条足以定位到具体文书。
            logger.error("his_writeback.http: 写入网络异常 req=%s err=%s", req_id, exc)
            return WritebackResult(ok=False, status="write_failed", message=f"网络异常：{exc}")
        if resp.status_code != 200:
            # 「HIS 明确拒绝」类失败同样必须进 error.log（2026-09-23 日志审计补）
            logger.error("his_writeback.http: 写入 HTTP 非 200 req=%s status=%d",
                         req_id, resp.status_code)
            return WritebackResult(
                ok=False, status="write_failed",
                message=f"HTTP {resp.status_code}", http_status=resp.status_code,
            )
        code, message, data = _envelope_code(resp)
        if code == wp.CODE_HIS_FINALIZED:
            # 已签名定稿拒收（2026-12-04 与厂商约定）：不是故障，不进 error 告警，
            # 留一条 warning 便于联调对账；对账不会重投 his_finalized。
            logger.warning("his_writeback.http: HIS 已定稿拒收 req=%s msg=%s", req_id, message)
            return finalized_result(message, http_status=200)
        if code != 0:
            logger.error("his_writeback.http: 写入被拒 req=%s code=%s msg=%s",
                         req_id, code, message)
            return WritebackResult(
                ok=False, status="write_failed",
                message=f"HIS 返回 code={code} {message}", http_status=200,
            )
        his_doc_id = data.get("record_id") or data.get("doc_id") or data.get("id")
        # 2. 刷新（刷新地址未配置则跳过，见 _http_refresh）
        return await _http_refresh(client, payload["visit_id"], payload["record_type"],
                                   req_id, his_doc_id)
    finally:
        if own_client:
            await client.aclose()


async def refresh_via_http(
    visit_id: str, target: str, record_no, his_doc_id: Optional[str],
    client: Optional[httpx.AsyncClient] = None,
) -> WritebackResult:
    """只补发刷新（refresh_failed 的补救，2026-12-04）：不再重发整份病历。

    record_no 只用于拼确定性幂等键（与整份回写时的刷新同键）。
    """
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=settings.his_writeback_timeout_seconds)
    try:
        req_id = _http_req_id(visit_id, target, record_no)
        return await _http_refresh(client, visit_id, target, req_id, his_doc_id)
    finally:
        if own_client:
            await client.aclose()
