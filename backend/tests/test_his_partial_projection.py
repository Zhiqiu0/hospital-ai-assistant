"""部分拆分（2026-12-04）：能拆多少发多少，拆不开的字段整个缺省，报文带 record_complete。

全部使用合成资料。基线 data/his_projection_baseline.json 由改造前的代码对十类规范渲染样例生成，
锁住「全部拆分成功时报文逐字段不变」这一不变量。
"""
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.his_adapter.record_projection import freeze_record_projection, project_record
from app.his_adapter.writeback_builder import build_writeback_payload
from app.models.encounter import Encounter
from app.models.medical_record import MedicalRecord, RecordVersion
from app.models.patient import Patient
from his_projection_support import STANDARD_TYPES, STANDARD_VARIANTS, build_standard_payload, standard_text

BASELINE = json.loads((Path(__file__).parent / "data" / "his_projection_baseline.json").read_text(encoding="utf-8"))
# 门诊模板本就不渲染的三节；正文有无法归属内容时它们不再下发空串清空。
_ABSENT_IN_OUTPATIENT = {"current_medications", "history_informant", "marital_history"}


def _base() -> str:
    """改写用的规范门诊正文（每个字段值互不相同，便于核对没有串字段）。"""
    return standard_text("outpatient", "filled")


def _assert_kept_except(payload: dict, missing: set) -> None:
    """record 里除 missing 外的字段与基线逐字相同，missing 中的键整个不出现（不是空串）。"""
    expected = BASELINE["outpatient:filled"]["record"]
    assert set(payload["record"]) == set(expected) - missing
    assert all(payload["record"][key] == expected[key] for key in payload["record"])


@pytest.mark.asyncio
async def test_standard_renders_payload_unchanged(async_db):
    """十类规范渲染 × 三种样例：报文与改造前逐字段一致，只多出 record_complete: true。"""
    assert len(BASELINE) == len(STANDARD_TYPES) * len(STANDARD_VARIANTS)
    for key, expected in BASELINE.items():
        record_type, variant = key.split(":")
        payload = await build_standard_payload(async_db, record_type, variant)
        assert payload.pop("record_complete") is True, key
        assert payload == expected, key


@pytest.mark.parametrize("record_type", STANDARD_TYPES)
@pytest.mark.parametrize("variant", STANDARD_VARIANTS)
def test_standard_renders_project_complete(record_type, variant):
    """规范渲染输出全部拆分成功：complete=true、放弃清单为空。"""
    projection = project_record(record_type, standard_text(record_type, variant))
    assert projection["complete"] is True and projection["omitted"] == []


@pytest.mark.asyncio
async def test_custom_section_only_drops_itself(async_db):
    """模板外章节不报错：自身只随全文；其他章节照常拆，正文未出现的章节不下发清空。"""
    text = _base() + "\n\n【医生自拟栏目】\n合成自拟内容"
    payload = await build_standard_payload(async_db, "outpatient", "custom", text)
    _assert_kept_except(payload, _ABSENT_IN_OUTPATIENT)
    for key in ("vitals", "diagnoses", "is_tcm"):
        assert payload[key] == BASELINE["outpatient:filled"][key]
    assert payload["record_complete"] is False and payload["full_text"] == text
    version = (await async_db.execute(RecordVersion.__table__.select())).first()
    frozen = json.dumps(version.content["his_projection"], ensure_ascii=False)
    # 冻结的放弃清单只写称谓/字段名/原因，医生自拟的标题和内容都不进快照。
    assert "医生自拟栏目" not in frozen and "合成自拟内容" not in frozen and "模板外章节" in frozen


@pytest.mark.asyncio
async def test_broken_composite_section_drops_only_its_fields(async_db):
    """治疗意见标签乱：只放弃该节四个字段（键不出现），体征/诊断/其余字段照发。"""
    text = _base().replace("治则治法：treatment_method内容", "治则：treatment_method内容")
    payload = await build_standard_payload(async_db, "outpatient", "treatment", text)
    _assert_kept_except(payload, {"treatment_method", "treatment_plan", "followup_advice", "precautions"})
    assert payload["vitals"] == BASELINE["outpatient:filled"]["vitals"]
    assert payload["diagnoses"] == BASELINE["outpatient:filled"]["diagnoses"]
    assert payload["record_complete"] is False


@pytest.mark.asyncio
async def test_unparseable_vitals_omit_vitals_only(async_db):
    """体征行认不出：vitals 整个缺省（不更新 HIS 测量值），四诊与体检正文照常拆。"""
    text = _base().replace("T:36.5℃ P:72次/分", "T:36.5℃ 神清 P:72次/分")
    payload = await build_standard_payload(async_db, "outpatient", "vitals", text)
    assert "vitals" not in payload
    _assert_kept_except(payload, set())
    assert payload["record_complete"] is False


@pytest.fixture
def _clients(async_db, monkeypatch):
    """真实路由与数据库，隔离审计/缓存；不访问任何外部服务。"""
    from httpx import ASGITransport, AsyncClient
    from app.core.security import get_current_user
    from app.database import get_db
    from app.main import app

    async def noop(*args, **kwargs):
        """审计与缓存失效不是本例断言目标。"""
    monkeypatch.setattr("app.api.v1.medical_records_write.log_action", noop)
    monkeypatch.setattr("app.config.settings.his_adapter_enabled", True)
    # 开启 HIS 只为让预览返回「需回写」；签发后的后台派发直接丢弃，不发任何网络请求。
    monkeypatch.setattr("app.his_adapter.bg_tasks.spawn", lambda coro, **kwargs: coro.close())
    app.dependency_overrides[get_db] = lambda: async_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="doctor", role="doctor", username="doctor")
    yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_unparseable_diagnoses_are_omitted_but_signable(async_db, _clients):
    """诊断行歧义：预览不列诊断且无需选主诊断；签发照常，回写缺 diagnoses；带确认提交则拒绝。"""
    async_db.add(Patient(id="dx-p", name="测试患者"))
    async_db.add(Encounter(id="dx-e", patient_id="dx-p", doctor_id="doctor", visit_type="outpatient",
                           status="in_progress", visit_no="dx-v", his_external_ref={"doctor_code": "D001"}))
    await async_db.flush()
    text = _base().replace("中医诊断：tcm_disease_diagnosis内容 — tcm_syndrome_diagnosis内容",
                           "中医诊断：甲 — 乙 — 丙")
    async with _clients as client:
        preview = (await client.post("/api/v1/medical-records/diagnosis-preview", json={
            "encounter_id": "dx-e", "record_type": "outpatient", "content": text})).json()
        assert preview["diagnoses"] == [] and preview["requires_confirmation"] is False
        assert preview["projection_error"] is None and preview["record_complete"] is False
        assert preview["his_writeback_required"] is True
        assert [(o["section"], o["fields"]) for o in preview["omitted"]] == [("诊断", ["diagnoses"])]
        stale = await client.post("/api/v1/medical-records/quick-save", json={
            "encounter_id": "dx-e", "record_type": "outpatient", "content": text,
            "confirmed_diagnoses": [{"name": "甲", "category": "tcm_disease", "is_primary": True}]})
        assert stale.status_code == 422
        signed = await client.post("/api/v1/medical-records/quick-save", json={
            "encounter_id": "dx-e", "record_type": "outpatient", "content": text})
        assert signed.status_code == 200, signed.text
    payload = await build_writeback_payload(async_db, "dx-e")
    assert "diagnoses" not in payload and payload["record_complete"] is False
    assert payload["is_tcm"] is True, "四诊字段有内容，中医病历判定不受诊断节放弃影响"
    _assert_kept_except(payload, set())


def test_preview_freeze_rejects_confirmation_for_dropped_diagnoses():
    """诊断节已放弃时，非空确认必须拒绝；空确认等同未确认（服务层同步校验）。"""
    import asyncio
    text = _base().replace("西医诊断：western_diagnosis内容", "西医诊断：甲 中医诊断：乙")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(freeze_record_projection(None, "", "outpatient", text,
                                             confirmed_diagnoses=[{"name": "甲", "is_primary": True}]))
    assert exc.value.status_code == 422
    frozen = asyncio.run(freeze_record_projection(None, "", "outpatient", text, confirmed_diagnoses=[]))
    assert "diagnoses" not in frozen and frozen["complete"] is False


@pytest.mark.parametrize("old,new,missing", [
    # 重复章节：不猜用哪一节，两处都作废。
    ("【过敏史】\nallergy_history内容", "【过敏史】\n甲\n\n【过敏史】\n乙", {"allergy_history"}),
    # 【】错位：本节作废，且可能藏有别的章节，正文未出现的章节一并不下发清空。
    ("history_present_illness内容", "history_present_illness内容 见【附件", {"history_present_illness"} | _ABSENT_IN_OUTPATIENT),
    # 页眉不认识：病发时间缺省。
    ("就诊时间：2026-12-01 09:00　病发时间：3天前", "就诊日期：2026-12-01", {"onset_time"} | _ABSENT_IN_OUTPATIENT),
])
def test_ambiguous_parts_drop_involved_fields(old, new, missing):
    """歧义只放弃涉及的字段；被放弃的字段名逐一记录在 omitted，其他字段与规范拆分一致。"""
    text = _base()
    assert old in text
    projection = project_record("outpatient", text.replace(old, new))
    expected = project_record("outpatient", text)["record"]
    assert set(projection["record"]) == set(expected) - missing
    assert all(projection["record"][k] == expected[k] for k in projection["record"])
    assert {f for entry in projection["omitted"] for f in entry["fields"]} == missing
    assert projection["complete"] is False and "diagnoses" in projection and "vitals" in projection


async def _store(db, eid: str, text: str, projection: dict | None, doctor_id: str | None = None,
                 doctor_code: str | None = None) -> None:
    """直接写入一份已签发版本（用于模拟改造前冻结的旧快照与签发快照里的医生）。"""
    db.add(Patient(id=f"{eid}-p", name="测试患者"))
    db.add(Encounter(id=eid, patient_id=f"{eid}-p", doctor_id="doctor", visit_type="outpatient",
                     status="completed", visit_no=eid,
                     his_external_ref={"doctor_code": doctor_code} if doctor_code else {}))
    record = MedicalRecord(encounter_id=eid, record_type="outpatient", status="submitted", current_version=1,
                           submitted_at=datetime(2026, 10, 12), patient_snapshot={"doctor_id": doctor_id})
    db.add(record)
    await db.flush()
    content = {"text": text} if projection is None else {"text": text, "his_projection": projection}
    db.add(RecordVersion(medical_record_id=record.id, version_no=1, source="doctor_signed", content=content))
    await db.flush()


@pytest.mark.asyncio
async def test_legacy_error_snapshot_redelivers_full_text_only(async_db):
    """改造前「全有或全无」冻结的 error 快照重投时仍只发全文，不按今天的规则重拆。"""
    text = _base() + "\n\n【自定义栏目】\n正文"
    await _store(async_db, "legacy-err", text, {"schema_version": 1, "record_type": "outpatient",
                                                "diagnosis_basis": [], "error": "HIS回写失败：存在未支持的自定义章节"})
    payload = await build_writeback_payload(async_db, "legacy-err")
    assert payload["full_text"] == text and payload["record_complete"] is False
    assert not {"record", "vitals", "diagnoses", "is_tcm"} & set(payload)


@pytest.mark.asyncio
async def test_legacy_success_snapshot_counts_as_complete(async_db):
    """改造前冻结的成功快照没有 complete/omitted 键：按全部拆分成功处理，报文与基线一致。"""
    text = _base()
    projection = await freeze_record_projection(async_db, "", "outpatient", text, confirmed_diagnoses=[
        {"name": d["name"], "category": d.get("category"), "is_primary": i == 0}
        for i, d in enumerate(project_record("outpatient", text)["diagnoses"])])
    del projection["complete"], projection["omitted"]
    await _store(async_db, "legacy-ok", text, projection, doctor_code="D001")
    payload = await build_writeback_payload(async_db, "legacy-ok")
    payload["meta"].pop("generated_at")
    expected = {**BASELINE["outpatient:filled"], "visit_id": "legacy-ok", "record_complete": True}
    # 文书序号由建档方式决定，与投影无关，两边都不比。
    expected.pop("record_no", None)
    payload.pop("record_no", None)
    assert payload == expected


async def _doctor(db, username: str, codes: tuple[str, ...], employee_no: str | None = None) -> str:
    """建一个医生账号并登记其 HIS 工号，返回账号 id。"""
    from app.models.user import DoctorCode, User
    user = User(username=username, password_hash="x", real_name="合成医生", role="doctor",
                employee_no=employee_no, is_active=True)
    db.add(user)
    await db.flush()
    for code in codes:
        db.add(DoctorCode(user_id=user.id, code=code))
    await db.flush()
    return user.id


@pytest.mark.asyncio
async def test_doctor_code_ignores_pushed_code_owned_by_signer(async_db):
    """一人多工号：推送工号即使登记在签发医生名下也不原样带回（可能是助理工号），
    带签发医生本人的工号（主工号规则详见 test_writeback_doctor_code.py）。"""
    signer = await _doctor(async_db, "multi", ("6069", "16029", "16039"))
    await _store(async_db, "dc-own", _base(), None, doctor_id=signer, doctor_code="16039")
    # 三个工号都没有主工号标记：按登记时间（库默认 now()，可能跨秒）再按工号取，
    # 这里只断言不是推送来的那个；确定性取数另见 test_writeback_doctor_code.py
    code = (await build_writeback_payload(async_db, "dc-own"))["meta"]["doctor_code"]
    assert code in {"6069", "16029"}


@pytest.mark.asyncio
async def test_doctor_code_ignores_pushed_code_of_another_doctor(async_db):
    """推送工号属于别人（转科改派/他人签发）：带签发医生自己的工号，署名锁定签发人。"""
    signer = await _doctor(async_db, "signer", ("7001",))
    await _doctor(async_db, "other", ("8001",))
    await _store(async_db, "dc-other", _base(), None, doctor_id=signer, doctor_code="8001")
    assert (await build_writeback_payload(async_db, "dc-other"))["meta"]["doctor_code"] == "7001"
    # 推送工号未登记在任何人名下：同样不认，仍取签发人自己的工号。
    await _store(async_db, "dc-unknown", _base(), None, doctor_id=signer, doctor_code="9999")
    assert (await build_writeback_payload(async_db, "dc-unknown"))["meta"]["doctor_code"] == "7001"


@pytest.mark.asyncio
async def test_doctor_code_without_pushed_code_keeps_original_order(async_db):
    """无推送工号：签发人首个工号 → 账号 employee_no；签发快照无医生时退回推送工号。"""
    coded = await _doctor(async_db, "coded", ("7101",), employee_no="E1")
    await _store(async_db, "dc-none", _base(), None, doctor_id=coded)
    assert (await build_writeback_payload(async_db, "dc-none"))["meta"]["doctor_code"] == "7101"
    plain = await _doctor(async_db, "plain", (), employee_no="E2")
    await _store(async_db, "dc-emp", _base(), None, doctor_id=plain)
    assert (await build_writeback_payload(async_db, "dc-emp"))["meta"]["doctor_code"] == "E2"
    await _store(async_db, "dc-nosigner", _base(), None, doctor_code="D009")
    assert (await build_writeback_payload(async_db, "dc-nosigner"))["meta"]["doctor_code"] == "D009"
