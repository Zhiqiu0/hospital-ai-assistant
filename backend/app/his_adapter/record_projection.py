"""将最终正文投影为 v1.4 字段并冻结到版本；局部拆不开只放弃对应字段，不阻断自由文本签发。"""
from copy import deepcopy

from sqlalchemy import select

from app.his_adapter._projection_diagnoses import enrich_diagnoses
from app.his_adapter._projection_parse import ProjectionError
from app.his_adapter._projection_record import project_record, settle_is_tcm
from app.his_adapter._projection_templates import TEMPLATES

__all__ = ["project_record", "freeze_record_projection", "projection_for_writeback",
           "load_diagnosis_basis", "add_dictionary_candidates"]


def _settle_primary(projection: dict, record_type: str) -> None:
    """v1.5非空诊断数组必须恰有一个医生明确选择的主诊断，不以排序猜测。

    不满足时只放弃 diagnoses 这一项（整体缺省=不更新 HIS 诊断），其余已拆出的字段照发；
    主诊断仍然只认医生显式确认，语义与改造前一致，绝不替医生挑一个。
    """
    diagnoses = projection.get("diagnoses")
    if diagnoses and sum(item.get("is_primary") is True for item in diagnoses) != 1:
        del projection["diagnoses"]
        section = next(name for name, field in TEMPLATES[record_type].items() if field == "@diagnoses")
        projection["omitted"] = [*projection.get("omitted", []), {
            "section": section, "fields": ["diagnoses"],
            "reason": "正文诊断与签发时明确选择的主诊断不一致，需核对并确认后修订"}]
        projection["complete"] = False
        settle_is_tcm(projection)
        return
    for item in diagnoses or []:
        item.setdefault("is_primary", False)


async def load_diagnosis_basis(db, encounter_id: str | None, previous_projection: dict | None = None) -> list[dict]:
    """首签取当前明确条目；修订只取历史快照，quickstart无接诊不查询任何患者资料。"""
    if previous_projection is not None:
        return deepcopy(previous_projection.get("diagnosis_basis", previous_projection.get("diagnoses", [])))
    if not encounter_id:
        return []
    from app.models.encounter import Diagnosis
    rows = (await db.execute(select(Diagnosis).where(Diagnosis.encounter_id == encounter_id)
                            .order_by(Diagnosis.sort_order, Diagnosis.created_at)
                            .execution_options(populate_existing=True))).scalars().all()
    candidates = []
    for row in rows:
        candidate = {"name": row.name, "category": row.category, "is_primary": row.is_primary}
        if row.code:
            candidate["code"] = row.code
            code_type = {"ICD10": "ICD10", "TCD_DIS": "GB95", "TCD_SYN": "GB95"}.get(row.code_type)
            if code_type:
                candidate["code_type"] = code_type
        if row.admission_condition:
            candidate["admission_condition"] = row.admission_condition
        candidates.append(candidate)
    return candidates


async def add_dictionary_candidates(db, parsed: list[dict], candidates: list[dict]) -> list[dict]:
    """首签时给「正文里有、条目里没有」的诊断按字典补编码候选，返回新列表不改入参。

    背景（2026-11-27 联调实测）：编码原先只来自问诊表单保存的诊断条目；病历生成后
    医生从诊断建议写入、或直接在正文里写的诊断没有对应条目，回写时全部无编码。
    规则与保存诊断条目时的自动补码一致，仍是确定性匹配、不猜：
      · 只处理正文里带明确类别标签的诊断（西医/中医疾病/中医证候），无标签的不补；
      · 名称与该类别对应字典的条目完全相同，且恰好命中一个编码才补；
      · 已有同名同类别条目的不动（医生选过的编码优先，哪怕它没有编码）。
    """
    from app.models.encounter import DiagnosisCode
    from app.services.diagnosis_service import CATEGORY_TO_CODE_TYPE

    known = {(item["name"].strip(), item.get("category")) for item in candidates}
    pending = [item for item in parsed if item.get("category") in CATEGORY_TO_CODE_TYPE
               and (item["name"], item["category"]) not in known]
    if not pending:
        return candidates
    rows = (await db.execute(
        select(DiagnosisCode.code, DiagnosisCode.name, DiagnosisCode.code_type)
        .where(DiagnosisCode.name.in_({item["name"] for item in pending}))
    )).all()
    codes: dict[tuple[str, str], list[str]] = {}
    for code, name, code_type in rows:
        codes.setdefault((code_type, name), []).append(code)
    extra = []
    for item in pending:
        dict_type = CATEGORY_TO_CODE_TYPE[item["category"]]
        matched = codes.get((dict_type, item["name"]), [])
        if len(matched) == 1:
            # 回写协议的编码体系口径：中医病/证统一为 GB95（与 load_diagnosis_basis 一致）。
            extra.append({"name": item["name"], "category": item["category"], "code": matched[0],
                          "code_type": "ICD10" if dict_type == "ICD10" else "GB95"})
    return candidates + extra


async def freeze_record_projection(db, encounter_id: str, record_type: str, content: str,
                                   previous_projection: dict | None = None,
                                   confirmed_diagnoses: list | None = None) -> dict:
    """签发时冻结体征和诊断编码；错误确认拒绝提交，局部拆不开的字段冻结为放弃状态。

    冻结结构：拆分出的 record / vitals / diagnoses / is_tcm（被放弃的项整个不出现），
    complete（是否全部拆成功）、omitted（放弃清单：章节称谓/字段名/原因，不含正文）、
    diagnosis_basis（签发依据）。正文一个规范章节都认不出时仍冻结为 error 快照（只回写全文）。
    """
    candidates = await load_diagnosis_basis(db, encounter_id, previous_projection)
    # 即使正文格式暂时错误，也冻结当时明确选择的候选供后续同名修订匹配。
    # basis仅是签发依据，不属于可发送diagnoses；失败依然禁止回写。
    basis = {"schema_version": 1, "record_type": record_type, "diagnosis_basis": deepcopy(candidates)}
    try:
        projection = project_record(record_type, content)
    except ProjectionError as exc:
        if confirmed_diagnoses is not None:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="正文无法可靠解析，请修正格式后重新核对诊断") from exc
        return {**basis, "error": str(exc)}
    has_diagnoses = "diagnoses" in projection
    if has_diagnoses and previous_projection is None and encounter_id:
        # 仅首签补字典候选；修订沿用历史快照，不拿今天的字典追补历史编码。
        candidates = await add_dictionary_candidates(db, projection["diagnoses"], candidates)
        basis["diagnosis_basis"] = deepcopy(candidates)
    if confirmed_diagnoses is not None and has_diagnoses:
        # 服务端重新解析本次正文，不能仅相信之前预览或空列表的真假值。
        from app.his_adapter._projection_confirmation import confirm_diagnoses
        projection["diagnoses"] = confirm_diagnoses(projection["diagnoses"], candidates, confirmed_diagnoses)
        basis["diagnosis_basis"] = deepcopy(projection["diagnoses"])
    elif confirmed_diagnoses:
        # 诊断节拆不开（预览不会列出诊断），客户端却提交了诊断确认：确认对象已不存在，拒绝而非忽略。
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="正文诊断无法可靠识别，请修正格式后重新核对诊断")
    elif has_diagnoses:
        projection["diagnoses"] = enrich_diagnoses(projection["diagnoses"], candidates)
    _settle_primary(projection, record_type)
    projection["diagnosis_basis"] = basis["diagnosis_basis"]
    # 诊断类别可能由候选条目补全（如中医病/证），定稿后重新判定是否中医病历。
    settle_is_tcm(projection)
    return projection


def projection_for_writeback(content, record_type: str) -> dict:
    """重试只读版本投影；旧版本仅反解正文，不从今天的接诊数据追补历史编码。

    返回值恒带 complete 与 omitted；正文一个章节都认不出或冻结为 error 快照时抛
    ProjectionError，由组装层降级为只回写全文。
    """
    if isinstance(content, dict) and "his_projection" in content:
        projection = content["his_projection"]
        if not isinstance(projection, dict) or projection.get("schema_version") != 1 or projection.get("record_type") != record_type:
            raise ProjectionError("HIS回写失败：版本投影格式不受支持")
        if projection.get("error"):
            # 含 error 的快照（含「全有或全无」时代的旧失败快照）一律只回写全文，不按今天的规则重拆。
            raise ProjectionError(projection["error"])
        # 先复制再处理：冻结在版本里的投影参与签名哈希，不能被重投过程改动。
        projection = deepcopy(projection)
        # 部分拆分改造前冻结的成功快照没有这两个键，它们当时就是全部拆分成功。
        projection.setdefault("complete", True)
        projection.setdefault("omitted", [])
        _settle_primary(projection, record_type)
        return projection
    text = content.get("text", "") if isinstance(content, dict) else content
    projection = project_record(record_type, text)
    _settle_primary(projection, record_type)
    return projection
