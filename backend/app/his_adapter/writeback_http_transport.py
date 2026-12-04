"""回写 HTTP 回落通道——传输层（his_adapter/writeback_http_transport.py）

2026-12-04 从 writeback_sender.py（448 行超标）拆出，内容为机械搬迁、行为不变：
  - _signed_headers   ：签名头（含请求级幂等键 X-Request-Id）
  - _post_with_retry  ：带指数退避的 POST 重试
  - _envelope_code    ：解析 HIS 统一响应信封
业务流程（写入 → 刷新、定稿拒收判定）在 writeback_http.py。
"""
import asyncio
import json
import time
import uuid
from typing import Optional

import httpx

from app.config import settings
from app.his_adapter.signing import compute_sign
from app.his_adapter.writeback_result import _coerce_code


def _signed_headers(body_raw: str, request_id: str) -> dict:
    """按规范给回写请求生成签名头（每次调用换新的 timestamp/nonce）。

    request_id 是**请求级幂等键**，与 timestamp/nonce 相反——它在整条重试链路上
    保持不变（2026-08-14 第八轮审计）：
      原先整条 HTTP 回写没有任何幂等键。HIS 处理慢导致 30s 读超时时（写入与刷新
      各 30s，很容易触发），HIS 其实已经把病历落库了，我方判为失败立刻原样重发，
      病案里就多一份；后面对账任务还会最多再重投 5 次，每次都是全新 nonce，
      HIS 无从判重。项目自己在 reconcile 与 event_bus 的注释里反复强调
      「重复回写 = 病案里出现两份病历」，发送侧却从未提供让 HIS 去重的手段。
      WS 通道用的是 msg_id，HTTP 这条对应下来就是这个头。

    **规范里有意不列这个头**（2026-08-15，别当成 spec↔code 不一致再报一次）：
    通道已定方案 B，这个头只走 HTTP 回落路径，写进规范只会让厂商读完一段话
    发现「本期无需实现」。2.5 已约定「忽略无法识别的字段」，多发一个头无害；
    真回落方案 A 时双方要重谈接口地址与凭证，届时再补进文档。
    """
    app_id = settings.his_writeback_app_id
    ts = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex
    sign = compute_sign(app_id, ts, nonce, body_raw, settings.his_writeback_app_secret)
    return {
        "X-App-Id": app_id,
        "X-Timestamp": ts,
        "X-Nonce": nonce,
        "X-Sign": sign,
        # 幂等键：同一份病历的所有重试（含对账重投）共用同一个值
        "X-Request-Id": request_id,
        "Content-Type": "application/json; charset=utf-8",
    }


# 5xx 重试的退避基数（秒）。原先是裸 continue，3 次重试在毫秒内打完——
# 对一台正在重启的 HIS 毫无意义，只是把重复写入的概率乘 3。
_RETRY_BACKOFF_BASE = 1.0


async def _post_with_retry(
    client: httpx.AsyncClient, url: str, body_raw: str, max_retries: int,
    *, request_id: Optional[str] = None,
) -> httpx.Response:
    """POST body_raw 到 url；网络异常或 5xx 时重试，最多 max_retries 次。

    request_id 贯穿整条重试链路不变，供 HIS 侧去重（见 _signed_headers）。
    """
    # 调用方不传时就地生成：保证「同一次 _post_with_retry 的所有重试」同键
    req_id = request_id or uuid.uuid4().hex
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            resp = await client.post(
                url, content=body_raw.encode("utf-8"),
                headers=_signed_headers(body_raw, req_id),
            )
            if resp.status_code >= 500 and attempt < max_retries:
                # 指数退避：给对面重启/过载留出恢复时间
                await asyncio.sleep(_RETRY_BACKOFF_BASE * (2 ** attempt))
                continue
            return resp
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt >= max_retries:
                raise
            await asyncio.sleep(_RETRY_BACKOFF_BASE * (2 ** attempt))
    # 理论不可达：循环要么 return 要么 raise
    raise last_exc  # type: ignore[misc]


def _envelope_code(resp: httpx.Response) -> tuple[int, str, dict]:
    """解析 HIS 返回的统一信封，返回 (code, message, data)；非 JSON 视为失败。"""
    try:
        body = resp.json()
    except (ValueError, json.JSONDecodeError):
        return -1, "响应非 JSON", {}
    return (
        _coerce_code(body.get("code", -1)),
        str(body.get("message", "")),
        (body.get("data") or {}),
    )
