"""回写 meta.doctor_code 取「签发医生本人主工号」（2026-12-04 改回）。

医院硬要求：同一医生在 HIS 有多个工号，note=「主工号」的是本人主工号，其余是
「附加工号（住院/助理）」；病历上不能出现助理名字。所以不能把推送工号原样带回
（推送工号可能是助理工号），也不能按 (created_at, id) 取——同批导入的工号
created_at 完全相同、id 是随机 UUID，取到哪个是随机的。

全部使用合成资料，直接驱动 _resolve_doctor_code。
"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.his_adapter.writeback_builder import _resolve_doctor_code
from app.models.user import DoctorCode, User

# 同批导入：所有工号登记时间完全相同（复现「排序随机」的前提）
_SAME_TIME = datetime(2026, 8, 13, 9, 0, 0)


async def _doctor(db, username: str, codes: list[tuple[str, str | None, datetime]],
                  employee_no: str | None = None) -> str:
    """建一个医生账号并按 (工号, note, 登记时间) 登记工号，返回账号 id。"""
    user = User(username=username, password_hash="x", real_name="合成医生", role="doctor",
                employee_no=employee_no, is_active=True)
    db.add(user)
    await db.flush()
    for code, note, created in codes:
        db.add(DoctorCode(user_id=user.id, code=code, note=note, created_at=created))
    await db.flush()
    return user.id


def _signed_by(doctor_id: str | None) -> SimpleNamespace:
    """只带签发快照的文书替身（_resolve_doctor_code 只读 patient_snapshot）。"""
    return SimpleNamespace(patient_snapshot={"doctor_id": doctor_id})


def _multi_codes() -> list[tuple[str, str | None, datetime]]:
    """一人三工号：助理工号码值最小，排在主工号前面，最能暴露「取错」。"""
    return [
        ("16039", "附加工号（住院/助理）", _SAME_TIME),
        ("6069", "主工号", _SAME_TIME),
        ("16029", "附加工号（住院/助理）", _SAME_TIME),
    ]


@pytest.mark.asyncio
async def test_推送助理工号时带回签发医生主工号(async_db):
    """推送的是本人名下的助理工号：不能原样带回，必须带主工号。"""
    signer = await _doctor(async_db, "multi-a", _multi_codes())
    code = await _resolve_doctor_code(async_db, _signed_by(signer), {"doctor_code": "16039"})
    assert code == "6069"


@pytest.mark.asyncio
async def test_推送主工号时仍是主工号(async_db):
    signer = await _doctor(async_db, "multi-b", [
        ("26039", "附加工号（住院/助理）", _SAME_TIME), ("2601", "主工号", _SAME_TIME)])
    code = await _resolve_doctor_code(async_db, _signed_by(signer), {"doctor_code": "2601"})
    assert code == "2601"


@pytest.mark.asyncio
async def test_无主工号标记时按登记时间再按工号确定性取第一个(async_db):
    """存量工号没有 note：先按 created_at，再按 code（不再按随机 UUID 的 id）。"""
    same = await _doctor(async_db, "no-note-same", [
        ("3903", None, _SAME_TIME), ("3901", None, _SAME_TIME), ("3902", None, _SAME_TIME)])
    # 多跑几次：结果必须恒定
    for _ in range(3):
        assert await _resolve_doctor_code(async_db, _signed_by(same), {}) == "3901"
    earlier = await _doctor(async_db, "no-note-time", [
        ("4901", None, datetime(2026, 8, 14)), ("4999", None, datetime(2026, 8, 13))])
    assert await _resolve_doctor_code(async_db, _signed_by(earlier), {"doctor_code": "4901"}) == "4999"


@pytest.mark.asyncio
async def test_兜底顺序不变(async_db):
    """无工号 → 账号 employee_no → 推送工号；签发快照无医生 → 推送工号。"""
    plain = await _doctor(async_db, "plain-e", [], employee_no="E9")
    assert await _resolve_doctor_code(async_db, _signed_by(plain), {"doctor_code": "P1"}) == "E9"
    bare = await _doctor(async_db, "bare", [])
    assert await _resolve_doctor_code(async_db, _signed_by(bare), {"doctor_code": "P2"}) == "P2"
    assert await _resolve_doctor_code(async_db, _signed_by(None), {"doctor_code": "P3"}) == "P3"
