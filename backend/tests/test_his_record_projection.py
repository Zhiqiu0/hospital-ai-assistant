"""回写必须来自该签发版本的正文，不能复活可变问诊里的旧字段。"""
from datetime import datetime

import pytest

from app.his_adapter.writeback_builder import build_writeback_payload
from app.models.encounter import Encounter, InquiryInput
from app.models.medical_record import MedicalRecord, RecordVersion
from app.models.patient import Patient
from app.services.ai.record_renderer import render_record


async def _signed(db, text, record_type="outpatient"):
    """仅使用合成资料，造一个已签发版本及刻意不一致的旧问诊。"""
    db.add(Patient(id="projection-p", name="测试患者"))
    db.add(Encounter(id="projection-e", patient_id="projection-p", doctor_id="doc",
                     visit_type="outpatient", status="completed", visit_no="test"))
    db.add(InquiryInput(encounter_id="projection-e", chief_complaint="旧主诉",
                        treatment_plan="旧处置", temperature="39", western_diagnosis="旧诊断"))
    record = MedicalRecord(id="projection-r", encounter_id="projection-e",
                           record_type=record_type, status="submitted", current_version=1,
                           submitted_at=datetime(2026, 10, 12))
    version = RecordVersion(medical_record_id=record.id, version_no=1,
                            content={"text": text}, source="doctor_signed")
    db.add_all([record, version])
    await db.flush()
    return record, version


@pytest.mark.asyncio
async def test_writeback_uses_final_text_and_clears_removed_fields(async_db):
    """最终改写和删除均以正文为准；删除字段显式空串下发给HIS清空。"""
    text = render_record("outpatient", {"chief_complaint": "终稿主诉", "physical_exam_vitals": "T:36.5℃"})
    await _signed(async_db, text)
    payload = await build_writeback_payload(async_db, "projection-e")
    assert payload["record"]["chief_complaint"] == "终稿主诉"
    assert payload["record"]["treatment_plan"] == ""
    assert payload["vitals"]["temperature"] == "36.5"
    assert payload["vitals"] == {"temperature": "36.5"}, "规范体征特例：未测项必须缺省，不得清空HIS已有测量值"
    assert payload["diagnoses"] == []


def _assert_full_text_only(payload, text):
    """降级报文：全文照发，四项拆分内容整体缺省（缺省=不更新，绝不能发空值清空 HIS），并标明不完整。"""
    assert payload["full_text"] == text
    assert not {"record", "vitals", "diagnoses", "is_tcm"} & set(payload)
    assert payload["record_complete"] is False
    assert payload["visit_id"] and payload["record_type"] and payload["status"] == "draft"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["任意自定义正文", "【自定义栏目】\n正文"])
async def test_unrecognizable_format_degrades_to_full_text_only(async_db, text):
    """一个规范章节都认不出时不能假装完成逐字段回填，更不能偷偷用旧问诊——降级为只回写全文。"""
    await _signed(async_db, text)
    _assert_full_text_only(await build_writeback_payload(async_db, "projection-e"), text)


@pytest.mark.asyncio
async def test_duplicate_section_omits_only_that_field(async_db):
    """重复章节不猜用哪一节：该字段整个缺省，其余（正文未出现的）字段仍按删除下发空串。"""
    text = "【主诉】\n头痛\n【主诉】\n胸痛"
    await _signed(async_db, text)
    payload = await build_writeback_payload(async_db, "projection-e")
    assert "chief_complaint" not in payload["record"] and payload["record"]["past_history"] == ""
    assert payload["record_complete"] is False and payload["full_text"] == text


@pytest.mark.asyncio
async def test_projection_failure_sends_full_text_only_and_records_real_outcome(async_db, monkeypatch):
    """格式拆不出时照常发送全文版报文，文书级状态如实记录本次发送结果，不沿用上次成功。"""
    from app.his_adapter import writeback_sender
    await _signed(async_db, "未知自由正文")
    encounter = await async_db.get(Encounter, "projection-e")
    encounter.his_external_ref = {"writeback_records": {"outpatient:1": {"status": "success"},
                                                       "course_record:2": {"status": "success"}}}
    sent = []

    async def refused(payload, client=None):
        sent.append(payload)
        return writeback_sender.WritebackResult(ok=False, status="write_failed", message="合成拒收")

    monkeypatch.setattr(writeback_sender, "_send_payload", refused)
    result = await writeback_sender.send_writeback(async_db, encounter.id, record_id="projection-r")
    assert len(sent) == 1
    _assert_full_text_only(sent[0], "未知自由正文")
    assert not result.ok and result.status == "write_failed"
    assert encounter.his_external_ref["writeback_records"]["outpatient:1"]["status"] == "write_failed"
    assert encounter.his_external_ref["writeback_records"]["course_record:2"]["status"] == "success"
    previous = dict(encounter.his_external_ref)
    result = await writeback_sender.send_writeback(async_db, encounter.id, record_id="missing")
    assert not result.ok
    assert encounter.his_external_ref == previous


@pytest.mark.parametrize("record_type", ["outpatient", "emergency", "admission_note", "first_course_record",
    "course_record", "senior_round", "discharge_record", "pre_op_summary", "op_record", "post_op_record"])
def test_all_standard_renderers_can_be_projected(record_type):
    """十类规范输出均可回写；已知全文专属字段不扩充厂商契约，也不误判非法。"""
    from app.his_adapter.record_projection import project_record
    from app.services.ai.record_schemas import get_schema
    data = {key: "测试内容" for key in get_schema(record_type)}
    data["physical_exam_vitals"] = "T:[未测] P:72次/分 BP:120/80mmHg"
    text = render_record(record_type, data, patient_gender="女")
    projection = project_record(record_type, text)
    assert projection["record_type"] == record_type


@pytest.mark.asyncio
async def test_frozen_coding_and_vitals_survive_later_encounter_changes(async_db):
    """冻结后重推不读取新诊断/新体征，版本投影篡改会使签名失效。"""
    from app.his_adapter.record_projection import freeze_record_projection
    from app.models.encounter import Diagnosis
    from app.services._record_signature import compute_sign_hash, verify_version_against
    text = render_record("outpatient", {"western_diagnosis": "高血压病", "physical_exam_vitals": "T:36.5℃"})
    record, version = await _signed(async_db, text)
    diagnosis = Diagnosis(encounter_id="projection-e", category="western", name="高血压病", code="I10", code_type="ICD10", is_primary=True)
    async_db.add(diagnosis)
    await async_db.flush()
    projection = await freeze_record_projection(async_db, "projection-e", "outpatient", text)
    version.content = {"text": text, "his_projection": projection}
    version.sign_hash = compute_sign_hash(content_text=text, patient_snapshot=None, doctor_id="",
        submitted_at_iso=record.submitted_at.isoformat(), prev_hash="0" * 64, his_projection=projection)
    assert verify_version_against(version, record)
    diagnosis.code = "CHANGED"
    diagnosis.name = "新诊断"
    payload = await build_writeback_payload(async_db, "projection-e")
    assert payload["diagnoses"][0]["code"] == "I10"
    assert payload["vitals"]["temperature"] == "36.5"
    projection["vitals"]["temperature"] = "99"
    assert not verify_version_against(version, record)


def test_legacy_signature_algorithm_is_unchanged():
    """旧版本无投影时仍使用原序列化输入，不能使历史签名全部失效。"""
    import hashlib
    import json
    from app.services._record_signature import compute_sign_hash
    original = {"content": "旧正文", "snapshot": {}, "doctor_id": "d", "submitted_at": "t", "prev_hash": "p"}
    expected = hashlib.sha256(json.dumps(original, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    assert compute_sign_hash(content_text="旧正文", patient_snapshot={}, doctor_id="d", submitted_at_iso="t", prev_hash="p") == expected


@pytest.mark.asyncio
async def test_changed_primary_name_is_not_guessed_or_given_old_code(async_db):
    """正文改名后无法确认原主诊断：诊断整节放弃，不能猜第一项或移植旧编码；其余字段照常冻结。"""
    from app.his_adapter.record_projection import freeze_record_projection
    text = render_record("outpatient", {"western_diagnosis": "新名称", "chief_complaint": "合成主诉"})
    await _signed(async_db, text)
    previous = {"diagnoses": [{"name": "旧名称", "category": "western", "code": "OLD", "is_primary": True}]}
    result = await freeze_record_projection(async_db, "projection-e", "outpatient", text, previous_projection=previous)
    assert "error" not in result and result["complete"] is False
    assert "diagnoses" not in result, "失败候选仅作冻结依据，不得冒充可发送的诊断数组"
    assert result["omitted"][-1]["fields"] == ["diagnoses"] and "主诊断" in result["omitted"][-1]["reason"]
    assert result["record"]["chief_complaint"] == "合成主诉"


@pytest.mark.asyncio
async def test_legacy_diagnosis_without_frozen_primary_omits_diagnoses_only(async_db):
    """旧版只有正文没有主诊断快照，不得用今天的主诊断伪装历史选择——诊断不发，其余字段照发。"""
    text = render_record("outpatient", {"western_diagnosis": "高血压病", "chief_complaint": "合成主诉"})
    await _signed(async_db, text)
    payload = await build_writeback_payload(async_db, "projection-e")
    assert payload["full_text"] == text and payload["record_complete"] is False
    assert payload["record"]["chief_complaint"] == "合成主诉"
    assert "diagnoses" not in payload
    # 诊断被放弃且正文无中医内容：是否中医病历无法断定，is_tcm 缺省而不是发 false。
    assert "is_tcm" not in payload


def test_alias_sections_cannot_overwrite_same_field():
    """同义标题不能覆盖同一个厂商字段：两节都放弃该字段（不猜用哪一节），不把一段正文悄悄丢掉。"""
    from app.his_adapter.record_projection import project_record
    projection = project_record("admission_note", "【主诉】\n甲\n【辅助检查】\n乙\n【辅助检查（入院前）】\n丙")
    assert "auxiliary_exam" not in projection["record"], "歧义字段整个缺省，不能发空串清空 HIS"
    assert projection["record"]["chief_complaint"] == "甲"
    assert projection["omitted"] == [{"section": "辅助检查、辅助检查（入院前）", "fields": ["auxiliary_exam"],
                                      "reason": "同义章节重复映射到相同字段"}]


def test_inline_second_diagnosis_label_is_not_part_of_name():
    """第二个类别标签未分隔时必须报歧义，不能把中医标签并入西医名称——诊断整节放弃。"""
    from app.his_adapter.record_projection import project_record
    projection = project_record("emergency", "【主诉】\n胸痛\n【诊断】\n西医诊断：甲 中医诊断：乙")
    assert "diagnoses" not in projection and projection["complete"] is False
    assert "诊断" in projection["omitted"][0]["reason"]
    assert projection["record"]["chief_complaint"] == "胸痛"


def test_assessment_and_standalone_medication_cannot_overwrite():
    """专项评估和独立用药节都投影同字段时必须拒绝覆盖：当前用药缺省。"""
    from app.his_adapter.record_projection import project_record
    projection = project_record("admission_note", "【当前用药】\n甲\n【专项评估】\n· 当前用药：乙")
    assert "current_medications" not in projection["record"]
    assert projection["omitted"][0]["fields"] == ["current_medications"]


@pytest.mark.asyncio
async def test_format_error_preserves_signed_diagnosis_basis_for_repair(async_db):
    """格式修好且诊断未改名时，可使用当时冻结的明确选择恢复回写，不读今天条目。"""
    from app.his_adapter.record_projection import freeze_record_projection
    from app.models.encounter import Diagnosis
    await _signed(async_db, "自由正文")
    diagnosis = Diagnosis(encounter_id="projection-e", name="高血压病", category="western", code="I10", code_type="ICD10", is_primary=True)
    async_db.add(diagnosis)
    failed = await freeze_record_projection(async_db, "projection-e", "outpatient", "自由正文")
    assert "error" in failed and "diagnoses" not in failed
    diagnosis.code = "CHANGED"
    diagnosis.name = "后来诊断"
    await async_db.flush()
    fixed = await freeze_record_projection(async_db, "projection-e", "outpatient",
        render_record("outpatient", {"western_diagnosis": "高血压病"}), previous_projection=failed)
    assert "error" not in fixed
    assert fixed["diagnoses"][0]["code"] == "I10"
    assert fixed["diagnoses"][0]["is_primary"] is True


# ── 2026-11-27 体检补测：系统自己产出的写法，分段器必须认 ──────────────────────────
_VITAL_INPUTS = [
    dict(temperature="36.5", pulse="72", respiration="18", bp_systolic="120", bp_diastolic="80",
         spo2="98", height="170", weight="65"),
    dict(spo2="98"),
    dict(bp_systolic="120"),
    dict(bp_diastolic="80"),
    dict(temperature="36.5", spo2="98.5"),
]


@pytest.mark.parametrize("record_type", ["outpatient", "emergency", "admission_note"])
@pytest.mark.parametrize("vitals", _VITAL_INPUTS)
def test_vitals_line_fed_to_model_is_projectable(record_type, vitals):
    """喂给模型的体征前缀（compose_physical_exam）会被照抄进正文：含下标 SpO₂ 与半侧血压 __ 也要能拆。"""
    from app.his_adapter.record_projection import project_record
    from app.services.ai.ai_utils import compose_physical_exam
    text = render_record(record_type, {"physical_exam_vitals": compose_physical_exam("", **vitals)})
    # 实测值原样拆出；未填的一侧血压缺省，不得变成空串或占位符下发。
    assert project_record(record_type, text)["vitals"] == vitals


@pytest.mark.parametrize("line", ["T:__℃", "BP:__mmHg", "BP:120/80/90mmHg", "T:36.5℃ 神清", "HR:80次/分"])
def test_vitals_tolerance_does_not_accept_unknown_shapes(line):
    """放宽只针对系统自己的两种写法；其余不认识的形状仍然拒绝，不猜数值。"""
    from app.his_adapter._projection_parse import ProjectionError, parse_vitals
    with pytest.raises(ProjectionError):
        parse_vitals(line)


def test_exam_leading_free_text_goes_to_physical_exam():
    """【体格检查】里标签行之前的自由文本（质控写入/手写查体）归入体检正文，与其余阳性体征合并。"""
    from app.his_adapter.record_projection import project_record
    text = render_record("outpatient", {"physical_exam_vitals": "T:36.5℃", "tcm_inspection": "神清",
                                        "physical_exam_text": "咽红"})
    record = project_record("outpatient", text.replace("望诊：", "双肺呼吸音清\n望诊：", 1))["record"]
    assert record["physical_exam"] == "双肺呼吸音清\n咽红" and record["tcm_inspection"] == "神清"
    # 只有自由文本、没有任何标签行时同样归入体检正文。
    bare = render_record("emergency", {}).replace("重点体征：[未填写，需补充]", "腹软无压痛")
    assert project_record("emergency", bare)["record"]["physical_exam"] == "腹软无压痛"


@pytest.mark.parametrize("body,ok", [
    ("急性上呼吸道感染\n西医诊断：急性上呼吸道感染", False),  # 一条无类别 + 同名带类别 = 重复
    ("西医诊断：1.甲；2.甲", False),
    ("中医诊断：感冒\n西医诊断：感冒", True),               # 类别都明确且不同，不算重复
])
def test_same_name_diagnoses_duplicate_rule(body, ok):
    """同名诊断只要有一条没写类别就算重复——否则补编码后两条完全相同，签发确认会莫名被拒。

    部分拆分后：重复只放弃诊断这一节（diagnoses 整个缺省），其余字段照常拆出。
    """
    from app.his_adapter.record_projection import project_record
    blank = "中医诊断：[未填写，需补充]\n西医诊断：[未填写，需补充]"
    text = render_record("outpatient", {"chief_complaint": "合成主诉"})
    assert blank in text
    projection = project_record("outpatient", text.replace(blank, body))
    assert projection["record"]["chief_complaint"] == "合成主诉"
    if ok:
        assert len(projection["diagnoses"]) == 2 and projection["complete"] is True
    else:
        assert "diagnoses" not in projection and projection["complete"] is False
        assert [e["fields"] for e in projection["omitted"]] == [["diagnoses"]]
        assert "重复" in projection["omitted"][0]["reason"]
