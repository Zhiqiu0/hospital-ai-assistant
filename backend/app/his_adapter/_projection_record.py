"""以章节为单位把规范正文投影为 v1.4 字段：能拆多少拆多少，拆不开的只放弃该节字段。

2026-12-04 起由「全有或全无」改为部分拆分（用户已确认的设计）：
  · 认识的章节照常拆成字段；
  · 某节拆不开（复合标签乱、体征行认不出、诊断行有歧义、重复/同义章节歧义）只放弃该节对应
    的字段——这些字段在 record 里整个缺省，绝不发空串（空串在协议里是「清空」）；
  · 放弃的字段与原因记入 omitted（只写章节称谓、字段名、原因，不写正文），complete 随之为 False；
  · 正文全部拆成功时，结果与改造前逐字段一致。
"""
import re

from app.his_adapter._projection_diagnoses import parse_diagnoses
from app.his_adapter._projection_parse import (
    ProjectionError, parse_vitals, reason_of, split_labeled, split_sections, value_of,
)
from app.his_adapter._projection_templates import TEMPLATES, VISIT_FIELDS, VITAL_FIELDS

_EXAM = {"望诊": "tcm_inspection", "闻诊": "tcm_auscultation", "切诊·舌象": "tongue_coating",
         "切诊·脉象": "pulse_condition", "其余阳性体征": "physical_exam", "重点体征": "physical_exam"}
_TREATMENT = {"治则治法": "treatment_method", "处理意见": "treatment_plan",
              "复诊建议": "followup_advice", "注意事项": "precautions"}
_ASSESSMENT = ("· 疼痛评估（NRS评分）", "· VTE风险", "· 营养风险", "· 心理状态",
               "· 康复需求", "· 当前用药", "· 宗教信仰/饮食禁忌")
_TCM_FIELDS = ("tcm_inspection", "tcm_auscultation", "tongue_coating", "pulse_condition")
# 放弃清单里除 record.* 外的两个整体字段：vitals（体征对象）与 diagnoses（诊断数组）。
_WHOLE = ("vitals", "diagnoses")
# 「正文没出现、但因有无法归属内容而不下发清空」的字段在放弃清单里的章节称谓。它们在正文里
# 本来就没有内容，冻结快照记录它（审计完整），签发弹窗不必向医生提示。
ABSENT_SECTION = "未出现的章节"


def _targets(field: str, record_type: str) -> set[str]:
    """一个模板章节会写入的全部目标字段；复合节展开成子字段，用于判重与整节放弃。"""
    if field == "@assessment":
        return {"current_medications"}
    if field == "@exam":
        # 入院记录的体格检查不分四诊标签，只有体征与体检正文两项。
        return {"physical_exam", "vitals"} if record_type == "admission_note" else set(_EXAM.values()) | {"vitals"}
    if field == "@treatment":
        return set(_TREATMENT.values())
    if field == "@diagnoses":
        return {"diagnoses"}
    return {field}


def _exam_fields(body: str, record: dict, vitals: dict, record_type: str) -> list[tuple[set, str]]:
    """体征与体检正文各自独立解析；返回拆不开的部分（字段集合, 原因），另一部分照常写入。"""
    problems: list[tuple[set, str]] = []
    if not value_of(body):
        return problems
    lines = body.splitlines()
    # 模板体征固定在首行，所有值从该行读取，禁止遍历任意叙述捞数字。
    first = lines[0].strip()
    if first.startswith(("T:", "T：", "P:", "P：", "BP:", "BP：", "R:", "R：", "SpO2:", "SpO₂:", "身高:", "体重:")):
        try:
            vitals.update(parse_vitals(first))
        except ProjectionError as exc:
            # 体征行认不出：只放弃 vitals（整体缺省=不更新 HIS 已有测量值），体检正文照常拆。
            problems.append(({"vitals"}, reason_of(exc)))
        lines = lines[1:]
    elif not value_of(first):
        lines = lines[1:]
    rest = "\n".join(lines).strip()
    if record_type == "admission_note":
        record["physical_exam"] = value_of(rest)
    elif value_of(rest):
        # 标签行之前的无标签文字归入体格检查正文（physical_exam）。质控建议「写入病历」、医生
        # 手写查体都会在【体格检查】里留下这样的自由文本；它本来就是体检内容，归入通用体检
        # 字段不算猜字段（2026-11-27 体检）。
        first_label = re.search(r"(?m)^[ \t]*(?:" + "|".join(map(re.escape, _EXAM)) + r")[：:]", rest)
        lead = value_of(rest[:first_label.start()] if first_label else rest)
        staged: dict[str, str] = {}
        try:
            parts = split_labeled(rest[first_label.start():], tuple(_EXAM)) if first_label else {}
            for label, value in parts.items():
                if _EXAM[label] in staged:
                    raise ProjectionError("HIS回写失败：普通体检包含多个同义标签")
                staged[_EXAM[label]] = value
        except ProjectionError as exc:
            # 四诊/体检标签乱：体检正文与四诊字段一并放弃（先暂存再提交，不会留下半截写入）。
            problems.append((set(_EXAM.values()), reason_of(exc)))
            return problems
        record.update(staged)
        if lead:
            record["physical_exam"] = "\n".join(v for v in (lead, record.get("physical_exam", "")) if v)
    return problems


def _fill_section(field: str, body: str, record: dict, vitals: dict, record_type: str) -> tuple[list, list]:
    """把一节正文写入字段；返回 (诊断列表, 拆不开的部分[(字段集合, 原因)])。"""
    try:
        if field == "@exam":
            return [], _exam_fields(body, record, vitals, record_type)
        if field == "@diagnoses":
            return parse_diagnoses(body), []
        if field == "@treatment":
            for label, value in split_labeled(body, tuple(_TREATMENT)).items():
                record[_TREATMENT[label]] = value
        elif field == "@assessment":
            record["current_medications"] = split_labeled(body, _ASSESSMENT).get("· 当前用药", "")
        else:
            record[field] = body
    except ProjectionError as exc:
        # 复合节标签乱/诊断行歧义：整节目标字段放弃（split_labeled 失败前不会写入任何值）。
        return [], [(_targets(field, record_type), reason_of(exc))]
    return [], []


def settle_is_tcm(projection: dict) -> None:
    """是否中医病历：有中医内容即为真；无中医内容但相关字段被放弃时无法断定，is_tcm 缺省。"""
    record, diagnoses = projection["record"], projection.get("diagnoses", [])
    if any(record.get(f) for f in _TCM_FIELDS) or any(
            item.get("category", "").startswith("tcm_") for item in diagnoses):
        projection["is_tcm"] = True
    elif any(set(entry["fields"]) & {*_TCM_FIELDS, "diagnoses"} for entry in projection.get("omitted", [])):
        projection.pop("is_tcm", None)
    else:
        projection["is_tcm"] = False


def project_record(record_type: str, text: str) -> dict:
    """纯确定性投影；已知全文专属段落仍留在full_text，不添加厂商私有字段。

    正文一个规范章节都认不出时抛 ProjectionError（只回写全文）；其余问题按节放弃并记入 omitted。
    """
    parts = split_sections(record_type, text)
    template = TEMPLATES[record_type]
    if record_type in {"outpatient", "emergency"}:
        record = dict.fromkeys(VISIT_FIELDS, "")
        record["onset_time"] = parts.onset or ""
    else:
        record = dict.fromkeys((field for field in template.values() if field and not field.startswith("@")), "")
    vitals = dict.fromkeys(VITAL_FIELDS, "") if "@exam" in template.values() else {}
    if "@exam" in template.values():
        record["physical_exam"] = ""
    if "@assessment" in template.values():
        record["current_medications"] = ""
    # 字段的规范顺序：放弃清单里的字段名按它排列，保证冻结结果稳定可比。
    order = [*record, *(w for w in _WHOLE if w != "vitals" or vitals)]
    problems = list(parts.omitted)
    # 复合节与独立节也可能指向同一字段，按目标字段检测重复而非只看标题；多节争同一字段即歧义。
    claims: dict[str, list[str]] = {}
    for name in parts.sections:
        if template.get(name):
            for target in _targets(template[name], record_type):
                claims.setdefault(target, []).append(name)
    clashes: dict[tuple, set] = {}
    for target, names in claims.items():
        if len(names) > 1:
            clashes.setdefault(tuple(names), set()).add(target)
    diagnoses: list = []
    for name, body in parts.sections.items():
        field = template.get(name)
        if field is None:
            continue  # 已通过白名单识别，既有协议未覆盖的字段仅全文存档。
        if body is None:
            # 重复或【】错位的章节：整节目标字段放弃。
            problems.append((name, _targets(field, record_type), parts.reasons[name]))
            continue
        found, broken = _fill_section(field, body, record, vitals, record_type)
        diagnoses = found or diagnoses
        problems.extend((name, fields, reason) for fields, reason in broken)
    for names, fields in clashes.items():
        problems.append(("、".join(names), fields, "同义章节重复映射到相同字段"))
    if parts.stray:
        # 正文有无法归属的内容时，没出现的章节可能就藏在其中：不按「医生删除」下发空串清空。
        present = {t for name in parts.sections if template.get(name) for t in _targets(template[name], record_type)}
        absent = {t for name, field in template.items() if field and name not in parts.sections
                  for t in _targets(field, record_type)} - present
        problems.append((ABSENT_SECTION, absent, "正文含无法归属的内容，缺失章节不下发清空"))
    omitted: list[dict] = []
    for section, fields, reason in problems:
        entry = {"section": section, "fields": [f for f in order if f in fields], "reason": reason}
        # 「未出现的章节」无字段可放弃时不必提示；其余（含模板外章节）一律如实记录。
        if (entry["fields"] or section != ABSENT_SECTION) and entry not in omitted:
            omitted.append(entry)
    dropped = {f for entry in omitted for f in entry["fields"]}
    projection = {"schema_version": 1, "record_type": record_type,
                  "record": {key: value for key, value in record.items() if key not in dropped}}
    if "vitals" not in dropped:
        # v1.4体征特别条款：未测/删除的体征缺省，不发清空指令；正文record字段仍保留空串。
        projection["vitals"] = {key: value for key, value in vitals.items() if value}
    if "diagnoses" not in dropped:
        projection["diagnoses"] = diagnoses
    projection["complete"] = not omitted
    projection["omitted"] = omitted
    settle_is_tcm(projection)
    return projection
