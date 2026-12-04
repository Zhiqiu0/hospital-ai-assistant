"""HIS回写测试的规范签发版本工厂，仅用于合成资料。"""
from datetime import datetime

from app.his_adapter.record_projection import freeze_record_projection
from app.models.medical_record import MedicalRecord, RecordVersion
from app.services.ai.record_renderer import render_record


async def seed_signed_projection(db, encounter_id, record_type="outpatient", data=None, text=None):
    """从模板正文冻结投影；诊断编码需由调用方事先添加显式诊断条目。"""
    text = text if text is not None else render_record(record_type, data or {})
    projection = await freeze_record_projection(db, encounter_id, record_type, text)
    record = MedicalRecord(encounter_id=encounter_id, record_type=record_type,
                           status="submitted", current_version=1, submitted_at=datetime(2026, 10, 12))
    db.add(record)
    await db.flush()
    version = RecordVersion(medical_record_id=record.id, version_no=1, source="doctor_signed",
                            content={"text": text, "his_projection": projection})
    db.add(version)
    await db.flush()
    return record, version


# ── 十类规范渲染的报文基线（2026-12-04 部分拆分改造）────────────────────────────
# 部分拆分改造前，用当时的代码对下列合成样例生成整份回写报文存为 JSON 基线；改造后
# 同样的样例必须逐字段一致（只允许多出 record_complete: true），锁住「拆分成功时报文不变」。
STANDARD_TYPES = ("outpatient", "emergency", "admission_note", "first_course_record", "course_record",
                  "senior_round", "discharge_record", "pre_op_summary", "op_record", "post_op_record")
STANDARD_VARIANTS = ("filled", "same", "empty")


def standard_text(record_type: str, variant: str) -> str:
    """按样例名渲染规范正文：filled 每字段不同值、same 全部同值、empty 全占位。"""
    from app.services.ai.record_schemas import get_schema
    keys = get_schema(record_type)
    if variant == "filled":
        data = {key: f"{key}内容" for key in keys}
        data["physical_exam_vitals"] = "T:36.5℃ P:72次/分 R:18次/分 BP:120/80mmHg SpO₂:98%"
    elif variant == "same":
        data = {key: "测试内容" for key in keys}
        data["physical_exam_vitals"] = "T:[未测] P:72次/分 BP:120/80mmHg"
    else:
        data = {}
    return render_record(record_type, data, patient_gender="女",
                         visit_time="2026-12-01 09:00", onset_time="3天前")


async def build_standard_payload(db, record_type: str, variant: str, text: str | None = None) -> dict:
    """签发（首个诊断显式确认为主诊断）并组装回写报文；去掉每次都变的生成时间。

    text 不传时用 standard_text 渲染；传入时 variant 只用于区分接诊编号（部分拆分用例改写正文用）。
    """
    from app.his_adapter.record_projection import project_record
    from app.his_adapter.writeback_builder import build_writeback_payload
    from app.models.encounter import Encounter
    from app.models.patient import Patient
    text = text if text is not None else standard_text(record_type, variant)
    encounter_id = f"std-{record_type}-{variant}"
    db.add(Patient(id=f"{encounter_id}-p", name="测试患者"))
    db.add(Encounter(id=encounter_id, patient_id=f"{encounter_id}-p", doctor_id="doc",
                     visit_type="emergency" if record_type == "emergency" else "outpatient",
                     status="completed", visit_no=encounter_id, his_external_ref={"doctor_code": "D001"}))
    await db.flush()
    # 按正文解析出的诊断顺序，把第一项显式确认为主诊断（模拟医生在签发弹窗里的选择）。
    # 诊断节被放弃时没有可确认的对象，确认列表为空（与前端不列诊断时一致）。
    parsed = project_record(record_type, text).get("diagnoses", [])
    confirmed = [{"name": item["name"], "category": item.get("category"), "is_primary": index == 0}
                 for index, item in enumerate(parsed)]
    projection = await freeze_record_projection(db, encounter_id, record_type, text,
                                                confirmed_diagnoses=confirmed)
    record = MedicalRecord(encounter_id=encounter_id, record_type=record_type, status="submitted",
                           current_version=1, submitted_at=datetime(2026, 10, 12))
    db.add(record)
    await db.flush()
    db.add(RecordVersion(medical_record_id=record.id, version_no=1, source="doctor_signed",
                         content={"text": text, "his_projection": projection}))
    await db.flush()
    payload = await build_writeback_payload(db, encounter_id, record_id=record.id)
    payload["meta"].pop("generated_at")
    return payload
