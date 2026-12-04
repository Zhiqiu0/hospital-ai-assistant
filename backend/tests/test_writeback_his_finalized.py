"""HIS「已定稿拒收」专用码 40901 → his_finalized（2026-12-04 与厂商约定）。

医生已在 HIS 里签名定稿本次就诊病历时，HIS 收到 record_writeback 不覆盖、回
code=40901。这不是故障：状态记 his_finalized，对账不重投、不计耗尽、不打 error
告警，结果照常推给医生频道。其他非 0 码保持 write_failed（会被重投）。
"""
import logging

import httpx
import pytest

from app.config import settings
from app.his_adapter import writeback_reconcile as wr
from app.his_adapter import ws_protocol as wp
from app.his_adapter.writeback_http import send_via_http
from app.his_adapter.writeback_result import STATUS_HIS_FINALIZED, WritebackResult
from app.his_adapter.writeback_ws import send_via_ws
from app.his_adapter.ws_manager import his_ws_manager
from wb_reconcile_support import AckRecorder, SameSession, mk_candidate, read_entry

PAYLOAD = {"visit_id": "V1", "record_type": "outpatient", "record_no": "1",
           "record": {"chief_complaint": "头晕"}}


def _errors(caplog) -> list:
    """本用例期间产生的 ERROR 及以上日志（error 会进 Sentry 告警）。"""
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_ws写入回40901_判his_finalized且不发刷新不告警(monkeypatch, caplog):
    rec = AckRecorder({wp.MSG_WRITEBACK: {"code": 40901, "message": "病历已签名"}})
    monkeypatch.setattr(his_ws_manager, "send_with_ack", rec)
    caplog.set_level(logging.INFO)

    result = await send_via_ws(dict(PAYLOAD))

    assert result.ok is False and result.status == STATUS_HIS_FINALIZED
    assert "病历已签名" in result.message and "40901" in result.message
    assert rec.types == [wp.MSG_WRITEBACK], "定稿拒收后不该再发刷新"
    assert not _errors(caplog), "定稿拒收不是故障，不能打 error 告警"


@pytest.mark.asyncio
async def test_ws字符串码40901同样识别(monkeypatch):
    """厂商回 "40901"（字符串）也要认出来，与 _coerce_code 归一口径一致。"""
    rec = AckRecorder({wp.MSG_WRITEBACK: {"code": "40901", "message": ""}})
    monkeypatch.setattr(his_ws_manager, "send_with_ack", rec)
    result = await send_via_ws(dict(PAYLOAD))
    assert result.status == STATUS_HIS_FINALIZED
    # HIS 没给 message 时用约定文案兜底
    assert wp.ERROR_TEXT[40901] in result.message


@pytest.mark.asyncio
async def test_ws写入回50000_仍是write_failed且告警(monkeypatch, caplog):
    rec = AckRecorder({wp.MSG_WRITEBACK: {"code": 50000, "message": "内部错误"}})
    monkeypatch.setattr(his_ws_manager, "send_with_ack", rec)
    result = await send_via_ws(dict(PAYLOAD))
    assert result.status == "write_failed"
    assert _errors(caplog), "真故障必须进 error.log"


@pytest.mark.asyncio
async def test_http信封40901_判his_finalized且不调刷新(monkeypatch, caplog):
    monkeypatch.setattr(settings, "his_writeback_url", "http://his/write")
    monkeypatch.setattr(settings, "his_writeback_refresh_url", "http://his/refresh")
    monkeypatch.setattr(settings, "his_writeback_app_id", "appMe")
    monkeypatch.setattr(settings, "his_writeback_app_secret", "sec")
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(200, json={"code": 40901, "message": "病历已签名"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await send_via_http(dict(PAYLOAD), client)
    await client.aclose()

    assert result.status == STATUS_HIS_FINALIZED and result.http_status == 200
    assert urls == ["http://his/write"], "定稿拒收后不该再调刷新"
    assert not _errors(caplog)


@pytest.mark.asyncio
async def test_his_finalized不是对账候选_其他失败码是(async_db):
    fin_enc, _ = await mk_candidate(async_db, status=STATUS_HIS_FINALIZED)
    bad_enc, _ = await mk_candidate(async_db, status="write_failed", visit_no="RC-002")
    picked = {enc.id for enc, _rec in await wr._find_candidates(async_db)}
    assert fin_enc not in picked, "his_finalized 不该被重投"
    assert bad_enc in picked, "write_failed（如 50000）必须仍会被重投"


@pytest.mark.asyncio
async def test_his_finalized达上限也不标耗尽不告警不重投(async_db, monkeypatch, caplog):
    import app.database as app_db
    monkeypatch.setattr(app_db, "AsyncSessionLocal", SameSession(async_db))
    monkeypatch.setattr("app.his_adapter.writeback_sender.send_writeback",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应重投")))
    enc_id, _ = await mk_candidate(async_db, status=STATUS_HIS_FINALIZED,
                                   attempts=wr.MAX_RECONCILE_ATTEMPTS)

    assert await wr.reconcile_once() == 0
    e = await read_entry(async_db, enc_id)
    assert not e.get("reconcile_exhausted")
    assert e.get("reconcile_attempts") == wr.MAX_RECONCILE_ATTEMPTS, "计数不该被动"
    assert not _errors(caplog)


@pytest.mark.asyncio
async def test_write_failed仍被对账整份重投(async_db, monkeypatch):
    import app.database as app_db
    monkeypatch.setattr(app_db, "AsyncSessionLocal", SameSession(async_db))
    monkeypatch.setattr(wr.his_ws_manager, "has_connection", lambda: True)
    calls = []

    async def fake_send(db, enc_id, record_id=None):
        calls.append(enc_id)
        return WritebackResult(ok=False, status="write_failed", message="HIS 返回 code=50000")

    monkeypatch.setattr("app.his_adapter.writeback_sender.send_writeback", fake_send)
    enc_id, _ = await mk_candidate(async_db, status="write_failed", attempts=1)
    await wr.reconcile_once()
    assert calls == [enc_id]
    assert (await read_entry(async_db, enc_id)).get("reconcile_attempts") == 2


@pytest.mark.asyncio
async def test_定稿拒收结果照常推给医生频道(monkeypatch):
    from app.his_adapter import writeback_dispatch as wd
    from app.his_adapter.event_bus import HisEventBus
    from app.his_adapter.writeback_result import finalized_result

    bus = HisEventBus()
    bus._unavailable = True
    monkeypatch.setattr(wd, "his_event_bus", bus)

    async def fake_send(db, enc_id, record_id=None):
        return finalized_result("病历已签名")

    import app.database as app_db
    monkeypatch.setattr(app_db, "AsyncSessionLocal", SameSession(None))
    monkeypatch.setattr("app.his_adapter.writeback_sender.send_writeback", fake_send)

    async with bus.subscription("his:doctor:doc-1") as q:
        await wd._execute_and_report("enc-1", "doc-1", "rec-1")
        evt = q.get_nowait()
    assert evt["type"] == "writeback_result"
    assert evt["ok"] is False and evt["status"] == STATUS_HIS_FINALIZED
    assert "病历已签名" in evt["message"]


def test_queue_shows_his_finalized_not_success():
    """叫号列表挑展示状态：失败优先，其次 HIS 已定稿，最后才是成功（2026-12-04 合并补）。"""
    from app.api.v1.his_queue import _worst_writeback_status

    def ref(*statuses):
        return {"writeback_records": {f"r:{i}": {"status": s} for i, s in enumerate(statuses)}}

    assert _worst_writeback_status(ref("success", "his_finalized")) == "his_finalized"
    assert _worst_writeback_status(ref("his_finalized", "write_failed")) == "write_failed"
    assert _worst_writeback_status(ref("success")) == "success"
