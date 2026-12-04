"""回写结果事件带文书标识 record_key（2026-12-04）。

住院一次接诊多份文书：事件此前只带 encounter_id，前端按接诊做通知 key，
B 文书的成功会关掉 A 文书的失败红框、队列状态也被 B 覆盖成 success。
现在事件带 record_key（与 writeback_records 状态条目键同构），
今日队列也下发各文书状态，前端按文书维护、展示取最差。
"""
import pytest

from app.his_adapter import ws_protocol as wp
from app.his_adapter.writeback_result import WritebackResult
from app.his_adapter.writeback_sender import send_refresh_only, send_writeback
from app.his_adapter.ws_manager import his_ws_manager
from wb_reconcile_support import KEY, AckRecorder, SameSession, mk_candidate

OK_ACK = {"code": 0, "message": "ok", "data": {}}


async def _report(monkeypatch, result: WritebackResult) -> dict:
    """驱动 _execute_and_report，返回发布到医生频道的那条事件。"""
    from app.his_adapter import writeback_dispatch as wd
    from app.his_adapter.event_bus import HisEventBus
    import app.database as app_db

    bus = HisEventBus()
    bus._unavailable = True          # 走进程内投递，不依赖 Redis
    monkeypatch.setattr(wd, "his_event_bus", bus)
    monkeypatch.setattr(app_db, "AsyncSessionLocal", SameSession(None))

    async def fake_send(db, enc_id, record_id=None):
        return result

    monkeypatch.setattr("app.his_adapter.writeback_sender.send_writeback", fake_send)
    async with bus.subscription("his:doctor:doc-1") as q:
        await wd._execute_and_report("enc-1", "doc-1", "rec-1")
        return q.get_nowait()


@pytest.mark.asyncio
async def test_事件带record_key(monkeypatch):
    evt = await _report(monkeypatch, WritebackResult(ok=False, status="write_failed",
                                                     record_key="course_record:2"))
    assert evt["record_key"] == "course_record:2"
    assert evt["encounter_id"] == "enc-1" and evt["status"] == "write_failed"


@pytest.mark.asyncio
async def test_拿不到record_key时事件缺省该字段(monkeypatch):
    evt = await _report(monkeypatch, WritebackResult(ok=False, status="skipped"))
    assert "record_key" not in evt


@pytest.mark.asyncio
async def test_整份回写与只补刷新的结果都带状态键(async_db, monkeypatch):
    rec = AckRecorder({wp.MSG_WRITEBACK: OK_ACK, wp.MSG_REFRESH: OK_ACK})
    monkeypatch.setattr(his_ws_manager, "has_connection", lambda: True)
    monkeypatch.setattr(his_ws_manager, "send_with_ack", rec)
    enc_id, rec_id = await mk_candidate(async_db, status="write_failed")
    assert (await send_writeback(async_db, enc_id, record_id=rec_id)).record_key == KEY
    enc2, rec2 = await mk_candidate(async_db, status="refresh_failed", visit_no="RC-002",
                                    entry_extra={"version_no": 1, "visit_id": "V"})
    assert (await send_refresh_only(async_db, enc2, rec2)).record_key == KEY


def test_今日队列下发各文书状态():
    from app.his_adapter.writeback_status import writeback_record_statuses

    ref = {"writeback_records": {"a:1": {"status": "write_failed"}, "b:1": {"status": "success"},
                                 "c:1": {"reconcile_attempts": 1}}}
    assert writeback_record_statuses(ref) == {"a:1": "write_failed", "b:1": "success"}
    assert writeback_record_statuses({}) == {}
