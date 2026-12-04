"""回写状态条目记录版本号，只补刷新前核对版本（2026-12-04）。

问题：refresh_failed 只补刷新只看状态，不看「HIS 收到的是哪个版本」。文书处于
refresh_failed 时管理员修订（新版本入库）而修订重推没落下状态、或与修订重推并发，
对账只发一条刷新就把状态改成 success，HIS 里留着旧版本。
修法：
  - 每次回写把 builder 选中的 RecordVersion.version_no 记进文书条目（version_no），
    不进发给 HIS 的报文；
  - 只补刷新前核对 条目版本 == 文书 current_version，不等/缺失 → 退回整份回写；
  - 落库时旧版本的结果不覆盖新版本的状态。
"""
import json

import pytest

from app.his_adapter import ws_protocol as wp
from app.his_adapter.writeback_builder import build_writeback_payload
from app.his_adapter.writeback_persist import _persist_writeback_status
from app.his_adapter.writeback_result import WritebackResult
from app.his_adapter.writeback_sender import send_refresh_only, send_writeback
from app.his_adapter.ws_manager import his_ws_manager
from app.models.medical_record import MedicalRecord, RecordVersion
from wb_reconcile_support import KEY, AckRecorder, mk_candidate, read_entry

OK_ACK = {"code": 0, "message": "ok", "data": {}}
STORED = {"visit_id": "V-ORIG", "record_type": "outpatient", "his_doc_id": "DOC-OLD"}


@pytest.fixture
def ws_online(monkeypatch):
    """本进程持有厂商 WS 连接，写入/刷新都回 0；记录发出的消息。"""
    rec = AckRecorder({wp.MSG_WRITEBACK: OK_ACK, wp.MSG_REFRESH: OK_ACK})
    monkeypatch.setattr(his_ws_manager, "has_connection", lambda: True)
    monkeypatch.setattr(his_ws_manager, "send_with_ack", rec)
    return rec


async def _revise(db, rec_id: str, text: str = "修订后正文") -> None:
    """模拟管理员修订：新增版本 2 并把 current_version 指过去（不落任何回写状态）。"""
    rec = await db.get(MedicalRecord, rec_id)
    db.add(RecordVersion(medical_record_id=rec_id, version_no=2,
                         content={"text": text}, source="manual"))
    rec.current_version = 2
    await db.commit()


@pytest.mark.asyncio
async def test_整份回写把所用版本号记进条目_且不进报文(async_db, ws_online):
    enc_id, rec_id = await mk_candidate(async_db, status="write_failed")
    await _revise(async_db, rec_id)
    result = await send_writeback(async_db, enc_id, record_id=rec_id)
    assert result.status == "success"
    assert (await read_entry(async_db, enc_id))["version_no"] == 2
    # 发给 HIS 的写入报文里不能出现内部版本号
    write_payload = ws_online.sent[0][1]
    assert ws_online.sent[0][0] == wp.MSG_WRITEBACK
    assert "version_no" not in json.dumps(write_payload, ensure_ascii=False)


@pytest.mark.asyncio
async def test_builder带出版本号但序列化报文不含(async_db):
    enc_id, rec_id = await mk_candidate(async_db, status="write_failed")
    payload = await build_writeback_payload(async_db, enc_id, record_id=rec_id)
    assert payload.version_no == 1
    assert "version_no" not in payload and "version_no" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_refresh_failed期间被修订_退回整份回写把新版本发出去(async_db, ws_online):
    """复现：条目记的是 v1 的 refresh_failed，文书已修订到 v2 且修订重推没落状态。"""
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed",
                                        entry_extra={**STORED, "version_no": 1})
    await _revise(async_db, rec_id, text="修订后正文")
    result = await send_refresh_only(async_db, enc_id, rec_id)
    assert result.status == "success"
    assert ws_online.types == [wp.MSG_WRITEBACK, wp.MSG_REFRESH], "必须重发整份（新版本）"
    assert ws_online.sent[0][1]["full_text"] == "修订后正文"
    assert (await read_entry(async_db, enc_id))["version_no"] == 2


@pytest.mark.asyncio
async def test_存量条目无版本号_视为未知退回整份回写(async_db, ws_online):
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed", entry_extra=STORED)
    await send_refresh_only(async_db, enc_id, rec_id)
    assert ws_online.types == [wp.MSG_WRITEBACK, wp.MSG_REFRESH]


@pytest.mark.asyncio
async def test_版本一致_只补刷新并保留版本号(async_db, ws_online):
    enc_id, rec_id = await mk_candidate(async_db, status="refresh_failed",
                                        entry_extra={**STORED, "version_no": 1})
    result = await send_refresh_only(async_db, enc_id, rec_id)
    assert result.status == "success" and ws_online.types == [wp.MSG_REFRESH]
    entry = await read_entry(async_db, enc_id)
    assert entry["status"] == "success" and entry["version_no"] == 1


@pytest.mark.asyncio
async def test_旧版本结果不覆盖新版本状态(async_db):
    """v1 的补刷新慢返回（success）时，条目已是 v2 的 write_failed：不得被改成 success。"""
    enc_id, _ = await mk_candidate(async_db, status="write_failed",
                                   entry_extra={"version_no": 2, "his_doc_id": "D2"})
    await _persist_writeback_status(async_db, enc_id, WritebackResult(ok=True, status="success"),
                                    KEY, version_no=1)
    entry = await read_entry(async_db, enc_id)
    assert entry["status"] == "write_failed" and entry["version_no"] == 2
    # 同版本 / 更新版本的结果照常覆盖
    await _persist_writeback_status(async_db, enc_id, WritebackResult(ok=True, status="success"),
                                    KEY, version_no=2)
    assert (await read_entry(async_db, enc_id))["status"] == "success"


def test_reconcile_picks_success_entry_with_stale_version():
    """对账兜底：条目 success 但版本号落后于文书当前版本 → 列为候选；旧条目无版本号不列（2026-12-04）。"""
    from types import SimpleNamespace
    from app.his_adapter.writeback_reconcile_store import _stale_success

    rec = SimpleNamespace(current_version=3)
    assert _stale_success({"status": "success", "version_no": 2}, rec) is True
    assert _stale_success({"status": "success", "version_no": 3}, rec) is False
    assert _stale_success({"status": "success"}, rec) is False            # 上线前旧条目
    assert _stale_success({"status": "his_finalized", "version_no": 1}, rec) is False
