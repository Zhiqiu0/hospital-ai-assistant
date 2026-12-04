"""手动回写端点单测（2026-08-13 复检修复：改走派发链路）。

修复前该端点就地调 send_writeback，只看本进程的 WS 连接——生产 2 worker 下
厂商长连接只挂在其中一个进程，请求落错 worker 就误判「WS 未连接」返回 skipped，
还会把队列上的回写状态覆写坏，医生反复点击结果随机。
改为与签发钩子相同的 dispatch_writeback：由持有连接的 worker 抢占执行。
"""
from datetime import date, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.models.encounter import Encounter
from app.models.patient import Patient


@pytest_asyncio.fixture
async def wb_client(async_db, monkeypatch):
    """开保险丝 + 覆盖鉴权与 DB 依赖，返回 (client, encounter_id, 派发记录)。"""
    from app.core.security import get_current_user
    from app.database import get_db
    from app.main import app
    from app.models.user import User

    monkeypatch.setattr(settings, "his_adapter_enabled", True)

    doctor = User(username="wb-doc", password_hash="x", real_name="回写医生", role="doctor")
    async_db.add(doctor)
    patient = Patient(name="回写患者", birth_date=date(1990, 1, 1))
    async_db.add(patient)
    await async_db.flush()
    enc = Encounter(
        patient_id=patient.id, doctor_id=doctor.id, visit_type="outpatient",
        visit_no="V-WB-1", status="in_progress", visited_at=datetime.now(),
        his_external_ref={"source": "admit_push", "hospital_code": "H1"},
    )
    async_db.add(enc)
    await async_db.commit()

    # 记录派发调用，验证走的是派发而非就地执行
    dispatched: list[tuple] = []

    from app.his_adapter import writeback_dispatch

    async def fake_dispatch(encounter_id, doctor_id, visit_no):
        dispatched.append((encounter_id, doctor_id, visit_no))

    monkeypatch.setattr(writeback_dispatch, "dispatch_writeback", fake_dispatch)

    app.dependency_overrides[get_db] = lambda: async_db
    app.dependency_overrides[get_current_user] = lambda: doctor
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac, enc.id, dispatched
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_manual_writeback_goes_through_dispatch(wb_client):
    """手动回写走派发：返回 dispatched，且派发函数被调用（带就诊号用于路由回来源诊室）。"""
    client, enc_id, dispatched = wb_client
    res = await client.post(f"/api/v1/his/encounter/{enc_id}/writeback")

    assert res.status_code == 200
    body = res.json()
    assert body["code"] == 0
    assert body["data"]["status"] == "dispatched"

    # 关键：确实走了派发（而不是就地 send_writeback 误判 WS 离线）
    assert len(dispatched) == 1
    assert dispatched[0][0] == enc_id
    assert dispatched[0][2] == "V-WB-1"


@pytest.mark.asyncio
async def test_manual_writeback_rejects_non_his_encounter(async_db, monkeypatch):
    """非 HIS 来源的接诊不该发起回写（避免无意义派发与状态污染）。"""
    from app.core.security import get_current_user
    from app.database import get_db
    from app.main import app
    from app.models.user import User

    monkeypatch.setattr(settings, "his_adapter_enabled", True)
    doctor = User(username="wb-doc2", password_hash="x", real_name="医生2", role="doctor")
    async_db.add(doctor)
    patient = Patient(name="普通患者", birth_date=date(1990, 1, 1))
    async_db.add(patient)
    await async_db.flush()
    enc = Encounter(patient_id=patient.id, doctor_id=doctor.id, visit_type="outpatient",
                    status="in_progress", visited_at=datetime.now())  # 无 his_external_ref
    async_db.add(enc)
    await async_db.commit()

    app.dependency_overrides[get_db] = lambda: async_db
    app.dependency_overrides[get_current_user] = lambda: doctor
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.post(f"/api/v1/his/encounter/{enc.id}/writeback")
    app.dependency_overrides.clear()

    assert res.json()["code"] == 40005


# ── 手动重试不重推 HIS 已定稿文书（2026-12-04 前后端口径统一）──────────────────
# 前端对 his_finalized 不显示重试按钮；后端此前却把它当「未成功」照样整份重推，
# 定稿文书被反复撞 40901。统一为：手动重试一律跳过 his_finalized。


async def _manual_retry(async_db, monkeypatch, statuses: dict[int, str]) -> tuple[dict, list]:
    """造一条 HIS 接诊，按 {record_no: 回写状态} 挂多份已签发门诊文书，调手动重试端点。

    文书按 record_no 递增依次签发（record_no 越大越新）。

    Returns:
        (响应信封 dict, 被派发的 record_no 列表)
    """
    import asyncio

    from app.core.security import get_current_user
    from app.database import get_db
    from app.his_adapter import writeback_dispatch
    from app.main import app
    from app.models.medical_record import MedicalRecord
    from app.models.user import User

    monkeypatch.setattr(settings, "his_adapter_enabled", True)
    doctor = User(username=f"wb-fin-{len(statuses)}-{min(statuses)}", password_hash="x",
                  real_name="定稿医生", role="doctor")
    async_db.add(doctor)
    patient = Patient(name="定稿患者", birth_date=date(1990, 1, 1))
    async_db.add(patient)
    await async_db.flush()
    enc = Encounter(
        patient_id=patient.id, doctor_id=doctor.id, visit_type="outpatient",
        visit_no="V-FIN", status="completed", visited_at=datetime.now(),
        his_external_ref={"source": "admit_push", "writeback_records": {
            f"outpatient:{no}": {"status": st} for no, st in statuses.items()}},
    )
    async_db.add(enc)
    await async_db.flush()
    no_by_id = {}
    for no in statuses:
        rec = MedicalRecord(encounter_id=enc.id, record_type="outpatient", status="submitted",
                            current_version=1, record_no=no,
                            submitted_at=datetime(2026, 12, 1, 8, no))
        async_db.add(rec)
        await async_db.flush()
        no_by_id[rec.id] = no
    await async_db.commit()

    sent: list = []

    async def fake_dispatch(encounter_id, doctor_id, visit_no, record_id=None,
                            refresh_only=False):
        sent.append(no_by_id.get(record_id))

    monkeypatch.setattr(writeback_dispatch, "dispatch_writeback", fake_dispatch)
    app.dependency_overrides[get_db] = lambda: async_db
    app.dependency_overrides[get_current_user] = lambda: doctor
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            res = await ac.post(f"/api/v1/his/encounter/{enc.id}/writeback")
            await asyncio.sleep(0.05)   # 让 spawn 出去的派发任务跑完
    finally:
        app.dependency_overrides.clear()
    return res.json(), sorted(sent)


@pytest.mark.asyncio
async def test_手动重试_跳过已定稿只补失败的(async_db, monkeypatch):
    body, sent = await _manual_retry(async_db, monkeypatch, {1: "his_finalized", 2: "write_failed"})
    assert sent == [2], "已定稿文书不得被手动重试整份重推"
    assert body["data"]["count"] == 1


@pytest.mark.asyncio
async def test_手动重试_全部完成时重推最新一份但跳过已定稿(async_db, monkeypatch):
    """最新一份是 his_finalized、较早一份 success：重推那份 success，而不是定稿的。"""
    body, sent = await _manual_retry(async_db, monkeypatch, {1: "success", 2: "his_finalized"})
    assert sent == [1]
    assert body["data"]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_手动重试_全是已定稿_不派发并明确提示(async_db, monkeypatch):
    body, sent = await _manual_retry(async_db, monkeypatch, {1: "his_finalized", 2: "his_finalized"})
    assert sent == []
    assert body["code"] == 0
    assert body["data"]["status"] == "his_finalized"
    assert body["data"]["count"] == 0
    assert "HIS 已定稿，无需重推" in body["data"]["message"]
