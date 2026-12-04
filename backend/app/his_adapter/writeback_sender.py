"""病历回写发送（门面）：组装 payload → 按通道下发（写入 + 刷新），结果落库。

通道选择（规范第 7 章）：HIS WebSocket 长连接在线时优先走方案 B（消息下行 + ack）；
离线时回落方案 A（HTTP POST 签名调用）；两者均不可用返回 skipped 安全空跑。

依赖配置（待厂商确认后填，见 config.py）：
  his_writeback_url / his_writeback_refresh_url / his_writeback_app_id /
  his_writeback_app_secret / his_writeback_timeout_seconds / his_writeback_max_retries

设计要点：
  - 回写地址未配置时直接返回 skipped（不报错），便于联调前空跑、上线前安全。
  - 签名方向：我方调 HIS，用 HIS 分配给我方的 his_writeback_app_* 凭证签名。
  - body_raw 固定序列化一次，签名与发送用同一份；重试时只换 timestamp/nonce/sign。
  - 写入成功后再调刷新（刷新地址未配置则跳过，由 HIS 自动刷新场景兼容）。
  - 写入被 HIS 以 40901（已签名定稿）拒收 → his_finalized，不当故障重投（2026-12-04）。
  - refresh_failed 的补救只补发刷新，不重发整份病历（send_refresh_only，2026-12-04）。

拆分（2026-12-04，原 448 行超过服务文件 250 行上限，按职责拆，本文件只留门面）：
  - writeback_result.py         ：WritebackResult、code 归一、定稿拒收结果
  - writeback_http_transport.py ：HTTP 签名头 / 重试 / 信封解析
  - writeback_http.py           ：HTTP 通道写入 + 刷新流程
  - writeback_ws.py             ：WS 通道写入 + 刷新流程
  - writeback_persist.py        ：结果落库 his_external_ref
  - writeback_refresh_only.py   ：refresh_failed 只补刷新
对外导入面不变：`from app.his_adapter.writeback_sender import send_writeback,
WritebackResult, ...` 照旧；测试打桩 writeback_sender.build_writeback_payload /
writeback_sender._send_payload 仍生效（send_writeback 在本模块按全局名查找它们）。
"""
import logging
from typing import Optional

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.his_adapter.writeback_builder import build_writeback_payload
from app.his_adapter.writeback_http import send_via_http
from app.his_adapter.writeback_http_transport import (  # noqa: F401  再导出，保持旧导入面
    _RETRY_BACKOFF_BASE, _envelope_code, _post_with_retry, _signed_headers,
)
from app.his_adapter.writeback_persist import _persist_writeback_status
from app.his_adapter.writeback_refresh_only import send_refresh_only  # noqa: F401  再导出
from app.his_adapter.writeback_result import (  # noqa: F401  再导出
    STATUS_HIS_FINALIZED, WritebackResult, _coerce_code,
)
from app.his_adapter.writeback_ws import send_via_ws as _send_via_ws
from app.his_adapter.ws_manager import his_ws_manager

logger = logging.getLogger(__name__)


def _record_key(payload: dict) -> str:
    """文书级状态键：record_type:record_no（无 record_no 的门急诊恒为 :0）。

    与规范 §2.5 幂等键的后两段一致——同一个键在 HIS 侧对应同一份文书，
    在我方 his_external_ref.writeback_records 里也对应同一份状态。
    """
    return "{}:{}".format(
        payload.get("record_type") or "",
        payload.get("record_no") if payload.get("record_no") is not None else "0",
    )


async def send_writeback(
    db: AsyncSession,
    encounter_id: str,
    app_version: str = "1.0.0",
    client: Optional[httpx.AsyncClient] = None,
    record_id: Optional[str] = None,
) -> WritebackResult:
    """把一份病历回写到 HIS（写入 + 刷新），并把结果落库。

    结果持久化（2026-08-11 技术债清偿 + 2026-08-29 粒度下沉）：
      - encounter.his_external_ref.writeback：最近一次回写摘要（叫号队列展示用）
      - encounter.his_external_ref.writeback_records[record_type:record_no]：
        **每份文书**各自的回写状态与对账计数。此前只有接诊级一份状态，
        住院多文书时后一份的成功会掩盖前一份的失败，对账永不补投。

    Args:
        db:           异步会话
        encounter_id: 接诊 ID
        app_version:  MediScribe 版本（写进 meta）
        client:       可注入的 httpx 客户端（测试用）；为空则内部创建
        record_id:    指定回写哪份文书；None 保持旧"最新已签发优先"行为

    Returns:
        WritebackResult
    """
    try:
        payload = await build_writeback_payload(
            db, encounter_id, app_version=app_version, record_id=record_id)
    except ValueError as exc:
        # 正文投影失败也必须落该文书的失败状态；否则管理员修订后仍会展示旧success。
        result = WritebackResult(ok=False, status="error", message=str(exc))
        logger.error("his_writeback.projection: encounter=%s error=%s", encounter_id, exc)
        key = getattr(exc, "record_key", None)
        if key:
            await _persist_writeback_status(db, encounter_id, result, key,
                                            version_no=getattr(exc, "version_no", None))
        result.record_key = key  # 供派发事件带给前端（按文书去重通知）
        return result
    # 连接池护栏（2026-08-11 审计修复）：payload 已读完，后面等 WS ack 最长可达
    # ~80s（10s×3 重发 ×2 条消息），这期间不该占着 asyncpg 连接。提交只读事务
    # 把连接还池；_persist_writeback_status 会另起短事务落库。
    # （db 为 None 仅出现在单测 mock 场景，生产恒为真实会话）
    if db is not None:
        await db.commit()
    result = await _send_payload(payload, client)
    # 幽灵键防护（2026-08-29 第八轮回归修复）：接诊无任何可用文书时 payload
    # 不带 record_no，_record_key 会兜出 "outpatient:0"——而 record_no 列
    # default=1，永远不存在对应的 MedicalRecord，对账按真实文书迭代永远
    # 清不掉它，队列红标被永久钉死。无文书标识时只落接诊级摘要。
    key = _record_key(payload) if payload.get("record_no") is not None else None
    # 把本次报文的 visit_id / record_type 记进文书条目：refresh_failed 只补刷新时
    # 要用「同原报文」的 visit_id（见 writeback_refresh_only.py）。
    # version_no：本次发出的是哪个版本（builder 挂在报文属性上，不进报文；打桩的
    # 普通 dict 没有该属性 → None，按「版本未知」处理）。
    await _persist_writeback_status(
        db, encounter_id, result, key,
        extra={"visit_id": payload.get("visit_id"), "record_type": payload.get("record_type")},
        version_no=getattr(payload, "version_no", None),
    )
    result.record_key = key  # 供派发事件带给前端（按文书去重通知）
    return result

async def _send_payload(
    payload: dict,
    client: Optional[httpx.AsyncClient] = None,
) -> WritebackResult:
    """回写发送（通道选择 + 写入 + 刷新）。payload 由 send_writeback 前置构建，
    本函数不再触库——2026-08-29 粒度下沉重构：payload 前置后 send_writeback
    才能拿到 record_type/record_no 做文书级落库键。"""
    # 通道选择：WS 长连接在线 → 方案 B；否则有 HTTP 地址 → 方案 A；都没有 → 空跑
    if his_ws_manager.has_connection():
        return await _send_via_ws(payload)
    if not settings.his_writeback_url:
        return WritebackResult(ok=False, status="skipped", message="回写地址未配置且 WS 未连接")
    return await send_via_http(payload, client)
