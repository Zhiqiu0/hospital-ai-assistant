"""refresh_failed 只补发刷新、不重发整份病历（2026-12-04）。

写入已成功（HIS 回过 code=0）、只是刷新没收到 ack 时状态为 refresh_failed。
此前对账/手动重试会把整份病历再 record_writeback 一遍——既无意义，又是
「覆盖 HIS 已定稿病历」的主要风险来源。现在只补发 record_refresh。
"""
import asyncio

import httpx
import pytest

from app.config import settings
from app.his_adapter import writeback_reconcile as wr
from app.his_adapter import ws_protocol as wp
from app.his_adapter.writeback_result import WritebackResult
from app.his_adapter.writeback_sender import send_refresh_only
from app.his_adapter.ws_manager import his_ws_manager
from wb_reconcile_support import AckRecorder, SameSession, mk_candidate, read_entry

OK_ACK = {"code": 0, "message": "ok", "data": {}}
# version_no=1：与 mk_candidate 造的文书 current_version 一致（版本核对通过才只补刷新，
# 见 test_writeback_version_gate.py）
STORED = {"visit_id": "V-ORIG", "record_type": "outpatient", "his_doc_id": "DOC-OLD",
          "version_no": 1}


def _no_full_send(*a, **k):
    """整份回写的替身：一旦被调用即判失败。"""
    raise AssertionError("refresh_failed 不该重发整份病历")


@pytest.fixture
def ws_online(monkeypatch):
    """本进程持有厂商 WS 连接，send_with_ack 由 AckRecorder 接管（写入/刷新都回 0）。"""
    rec = AckRecorder({wp.MSG_WRITEBACK: OK_ACK, wp.MSG_REFRESH: OK_ACK})
    monkeypatch.setattr(his_ws_manager, "has_connection", lambda: True)
    monkeypatch.setattr(his_ws_manager, "send_with_ack", rec)
    monkeypatch.setattr("app.his_adapter.writeback_sender.send_writeback", _no_full_send)
    return rec


@pytest.mark.asyncio
async def test_ws只补发刷新_成功后success且保留his_doc_id(async_db, ws_online):
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed", attempts=2,
                                        entry_extra=STORED)
    result = await send_refresh_only(async_db, enc_id, rec_id)

    assert result.ok and result.status == "success"
    assert ws_online.types == [wp.MSG_REFRESH], "只能发 record_refresh"
    # visit_id 用原报文里记下的值，target=record_type
    assert ws_online.sent[0][1] == {"visit_id": "V-ORIG", "target": "outpatient"}
    e = await read_entry(async_db, enc_id)
    assert e["status"] == "success" and e["his_doc_id"] == "DOC-OLD"
    assert "reconcile_attempts" not in e, "成功即清零对账计数"


@pytest.mark.asyncio
async def test_存量条目无visit_id_按接诊推导(async_db, ws_online):
    """本功能上线前写入的条目没有 visit_id：按 builder 同规则取 his_visit_no。"""
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed",
                                        entry_extra={"version_no": 1})
    await send_refresh_only(async_db, enc_id, rec_id)
    assert ws_online.sent == [(wp.MSG_REFRESH, {"visit_id": "HV-001", "target": "outpatient"})]


@pytest.mark.asyncio
async def test_刷新仍失败_保持refresh_failed不改写文书号(async_db, monkeypatch):
    rec = AckRecorder({wp.MSG_REFRESH: {"code": 50000}})
    monkeypatch.setattr(his_ws_manager, "has_connection", lambda: True)
    monkeypatch.setattr(his_ws_manager, "send_with_ack", rec)
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed", entry_extra=STORED)
    result = await send_refresh_only(async_db, enc_id, rec_id)
    assert result.status == "refresh_failed" and rec.types == [wp.MSG_REFRESH]
    e = await read_entry(async_db, enc_id)
    assert e["status"] == "refresh_failed" and e["his_doc_id"] == "DOC-OLD"


@pytest.mark.asyncio
async def test_http通道只调刷新地址(async_db, monkeypatch):
    monkeypatch.setattr(his_ws_manager, "has_connection", lambda: False)
    monkeypatch.setattr(settings, "his_writeback_url", "http://his/write")
    monkeypatch.setattr(settings, "his_writeback_refresh_url", "http://his/refresh")
    monkeypatch.setattr(settings, "his_writeback_app_id", "appMe")
    monkeypatch.setattr(settings, "his_writeback_app_secret", "sec")
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers["X-Request-Id"]))
        return httpx.Response(200, json={"code": 0, "data": {}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed", entry_extra=STORED)
    result = await send_refresh_only(async_db, enc_id, rec_id, client=client)
    await client.aclose()

    assert result.status == "success"
    # 只打刷新地址；幂等键与整份回写时第二步的刷新同键
    assert seen == [("http://his/refresh", "wb-V-ORIG-outpatient-1:refresh")]


@pytest.mark.asyncio
async def test_状态已变为write_failed_退回整份回写(async_db, monkeypatch):
    calls = []

    async def fake_full(db, enc_id, record_id=None, client=None):
        calls.append(record_id)
        return WritebackResult(ok=True, status="success")

    monkeypatch.setattr("app.his_adapter.writeback_sender.send_writeback", fake_full)
    enc_id, rec_id = await mk_candidate(async_db, status="write_failed", entry_extra=STORED)
    await send_refresh_only(async_db, enc_id, rec_id)
    assert calls == [rec_id], "没写进去的病历不能只刷新了事"


@pytest.mark.asyncio
async def test_拿不到visit_id_退回整份回写(async_db, monkeypatch):
    calls = []

    async def fake_full(db, enc_id, record_id=None, client=None):
        calls.append(record_id)
        return WritebackResult(ok=True, status="success")

    monkeypatch.setattr("app.his_adapter.writeback_sender.send_writeback", fake_full)
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed",
                                        visit_no="", his_visit_no=None)
    await send_refresh_only(async_db, enc_id, rec_id)
    assert calls == [rec_id]


@pytest.mark.asyncio
async def test_对账本地执行_只发刷新(async_db, monkeypatch, ws_online):
    import app.database as app_db
    monkeypatch.setattr(app_db, "AsyncSessionLocal", SameSession(async_db))
    enc_id, _ = await mk_candidate(async_db, status="refresh_failed", attempts=1,
                                   entry_extra=STORED)
    assert await wr.reconcile_once() == 1
    assert ws_online.types == [wp.MSG_REFRESH], "对账遇 refresh_failed 不得发 record_writeback"
    assert (await read_entry(async_db, enc_id))["status"] == "success"


@pytest.mark.asyncio
async def test_对账跨worker广播带只刷新标记(async_db, monkeypatch):
    import app.database as app_db
    monkeypatch.setattr(app_db, "AsyncSessionLocal", SameSession(async_db))
    monkeypatch.setattr(wr.his_ws_manager, "has_connection", lambda: False)
    monkeypatch.setattr(wr.settings, "his_writeback_url", "", raising=False)
    got = []

    async def fake_dispatch(encounter_id, doctor_id, visit_no, record_id=None,
                            refresh_only=False):
        got.append(refresh_only)

    monkeypatch.setattr("app.his_adapter.writeback_dispatch.dispatch_writeback", fake_dispatch)
    await mk_candidate(async_db, status="refresh_failed", entry_extra=STORED)
    await mk_candidate(async_db, status="write_failed", visit_no="RC-002")
    await wr.reconcile_once()
    assert sorted(got) == [False, True], "refresh_failed 带只刷新标记，write_failed 不带"


@pytest.mark.asyncio
async def test_广播指令带标记且执行端调send_refresh_only(monkeypatch):
    """派发方无连接 → 广播指令含 refresh_only；持连接的消费方据此只补刷新。"""
    from app.his_adapter import writeback_dispatch as wd
    from app.his_adapter.event_bus import HisEventBus

    bus = HisEventBus()
    bus._unavailable = True
    monkeypatch.setattr(wd, "his_event_bus", bus)
    monkeypatch.setattr(wd, "CLAIM_WAIT_SECONDS", 0.01)

    class _Mgr:
        connected = False

        def has_connection(self):
            return self.connected

        def has_visit(self, v):
            return True

    mgr = _Mgr()
    monkeypatch.setattr(wd, "his_ws_manager", mgr)
    async with bus.subscription(wd.WB_CMD_CHANNEL) as q:
        await wd.dispatch_writeback("enc-1", "doc-1", "V1", record_id="rec-1",
                                    refresh_only=True)
        cmd = q.get_nowait()
    assert cmd["refresh_only"] is True and cmd["record_id"] == "rec-1"

    # 执行端：持连接的 worker 收到指令 → 只补刷新，绝不整份回写
    called = []

    async def fake_refresh(db, encounter_id, record_id, client=None):
        called.append((encounter_id, record_id))
        return WritebackResult(ok=True, status="success")

    import app.database as app_db
    monkeypatch.setattr(app_db, "AsyncSessionLocal", SameSession(None))
    monkeypatch.setattr("app.his_adapter.writeback_sender.send_refresh_only", fake_refresh)
    monkeypatch.setattr("app.his_adapter.writeback_sender.send_writeback", _no_full_send)
    mgr.connected = True
    cmd["req_id"] = "fresh-req"   # 派发方兜底已抢过原 req_id，换新键模拟另一条指令
    await wd._maybe_execute(cmd)
    assert called == [("enc-1", "rec-1")]


@pytest.mark.asyncio
async def test_手动重试端点_refresh_failed走只刷新(async_db, monkeypatch):
    """手动重试：refresh_failed 的文书派发时带 refresh_only=True，其余失败照旧整份。"""
    from httpx import ASGITransport, AsyncClient

    from app.core.security import get_current_user
    from app.database import get_db
    from app.his_adapter import writeback_dispatch
    from app.main import app
    from app.models.encounter import Encounter
    from app.models.medical_record import MedicalRecord
    from app.models.user import User

    monkeypatch.setattr(settings, "his_adapter_enabled", True)
    doctor = User(username="wb-ro-doc", password_hash="x", real_name="补刷医生", role="doctor")
    async_db.add(doctor)
    await async_db.flush()
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed", entry_extra=STORED)
    enc = await async_db.get(Encounter, enc_id)
    enc.doctor_id = doctor.id
    # 同一接诊再加一份 write_failed 的文书（record_no=2）
    rec2 = MedicalRecord(encounter_id=enc_id, record_type="outpatient", status="submitted",
                         current_version=1, record_no=2)
    async_db.add(rec2)
    ref = dict(enc.his_external_ref)
    ref["writeback_records"] = {**ref["writeback_records"],
                                "outpatient:2": {"status": "write_failed"}}
    enc.his_external_ref = ref
    await async_db.commit()

    got = {}

    async def fake_dispatch(encounter_id, doctor_id, visit_no, record_id=None,
                            refresh_only=False):
        got[record_id] = refresh_only

    monkeypatch.setattr(writeback_dispatch, "dispatch_writeback", fake_dispatch)
    app.dependency_overrides[get_db] = lambda: async_db
    app.dependency_overrides[get_current_user] = lambda: doctor
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            res = await ac.post(f"/api/v1/his/encounter/{enc_id}/writeback")
            await asyncio.sleep(0.05)   # 让 spawn 出去的派发任务跑完
    finally:
        app.dependency_overrides.clear()
    assert res.json()["data"]["count"] == 2
    assert got == {rec_id: True, rec2.id: False}


@pytest.mark.asyncio
async def test_对账本地有连接但非来源连接_走广播(async_db, monkeypatch):
    """本进程有连接、却不是该就诊的来源连接 → 不就地发，改走广播让来源 worker 执行（2026-12-04 实测补）。"""
    import app.database as app_db
    monkeypatch.setattr(app_db, "AsyncSessionLocal", SameSession(async_db))
    monkeypatch.setattr(wr.his_ws_manager, "has_connection", lambda: True)
    monkeypatch.setattr(wr.his_ws_manager, "has_visit", lambda v: False)
    monkeypatch.setattr(wr.settings, "his_writeback_url", "", raising=False)
    got = []

    async def fake_dispatch(encounter_id, doctor_id, visit_no, record_id=None,
                            refresh_only=False):
        got.append(visit_no)

    monkeypatch.setattr("app.his_adapter.writeback_dispatch.dispatch_writeback", fake_dispatch)
    await mk_candidate(async_db, status="write_failed", visit_no="RC-009")
    await wr.reconcile_once()
    assert got == ["RC-009"], "非来源连接所在 worker 必须广播，不能就地发给不相干的诊室"
