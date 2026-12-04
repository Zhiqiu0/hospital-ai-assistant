"""回写/对账单测共用桩（2026-12-04：40901 定稿拒收 / 只补刷新 / 对账节流三组用例共用）。"""
from datetime import datetime

from app.models.encounter import Encounter
from app.models.medical_record import MedicalRecord, RecordVersion
from app.models.patient import Patient

KEY = "outpatient:1"   # 造出来的那份门诊文书的状态键


class SameSession:
    """让模块内 `async with AsyncSessionLocal() as db` 复用测试会话
    （SQLite :memory: 每个新连接都是独立空库，与 test_reconcile_offline_branch 同手法）。"""

    def __init__(self, db):
        self._db = db

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc):
        return False


async def mk_candidate(db, *, status: str, attempts: int = 0, entry_extra=None,
                       visit_no: str = "RC-001", his_visit_no: str | None = "HV-001"):
    """造一条 HIS 来源接诊 + 一份已签发门诊文书，文书级回写状态按参数给定。

    Returns:
        (encounter_id, record_id)
    """
    p = Patient(name="对账", gender="male")
    db.add(p)
    await db.flush()
    entry = {"status": status, "reconcile_attempts": attempts, **(entry_extra or {})}
    ref = {"source": "admit_push", "hospital_code": "H1",
           "writeback_records": {KEY: entry}}
    if his_visit_no is not None:
        ref["his_visit_no"] = his_visit_no
    enc = Encounter(patient_id=p.id, doctor_id="doc-1", visit_type="outpatient",
                    visit_no=visit_no, visited_at=datetime.now(), his_external_ref=ref)
    db.add(enc)
    await db.flush()
    rec = MedicalRecord(encounter_id=enc.id, record_type="outpatient",
                        status="submitted", submitted_at=datetime.now(),
                        current_version=1, record_no=1)
    db.add(rec)
    await db.flush()
    db.add(RecordVersion(medical_record_id=rec.id, version_no=1,
                         content={"text": "正文"}, source="manual"))
    await db.commit()
    return enc.id, rec.id


async def read_entry(db, enc_id) -> dict:
    """重新读出该接诊那份文书的回写条目（先 expire 防读到会话缓存）。"""
    db.expire_all()
    enc = await db.get(Encounter, enc_id)
    return ((enc.his_external_ref or {}).get("writeback_records") or {}).get(KEY) or {}


class AckRecorder:
    """替身 send_with_ack：记录发出的 (消息类型, payload)，按类型回预设 ack。"""

    def __init__(self, acks: dict):
        self.acks = acks            # {msg_type: ack dict}
        self.sent: list[tuple[str, dict]] = []

    async def __call__(self, msg_type, payload, app_id, secret, prefer_visit=""):
        self.sent.append((msg_type, dict(payload)))
        return self.acks[msg_type]

    @property
    def types(self) -> list[str]:
        return [t for t, _ in self.sent]
