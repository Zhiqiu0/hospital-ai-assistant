"""严格分段与体征解析：不借用带启发式的质控解析器，不从自由叙述猜字段。"""
import re
from dataclasses import dataclass, field

from app.his_adapter._projection_templates import (
    FOOTERS, FULLTEXT_ONLY_SECTIONS, TEMPLATES, TITLES, VITAL_FIELDS,
)


class ProjectionError(ValueError):
    """可签发但不能安全逐字段回写；消息不含患者正文。"""


def reason_of(exc: ProjectionError) -> str:
    """放弃原因只保留问题描述，去掉整体失败时代的「HIS回写失败：」前缀；不含正文。"""
    return str(exc).removeprefix("HIS回写失败：")


@dataclass
class SplitResult:
    """以章节为单位的分段结果（2026-12-04 由「全有或全无」改为部分拆分）。

    sections：按出现顺序的已识别章节；值为 None 表示该节存在但内容不可用（重复/标记歧义），
              不可用原因记在 reasons 里，由投影层放弃这一节对应的全部字段。
    onset：门急诊病发时间；None 表示页眉拆不开，onset_time 须缺省而非清空。
    omitted：与具体字段无关或只涉及页眉的放弃项，元素为 (章节称谓, 字段集合, 原因)。
    stray：正文里有无法归属到任何已识别章节的内容（模板外章节、页眉不认识、【】错位）——
           此时正文里「没出现的章节」也可能藏在这些内容里，投影层不得把它们当作删除去清空。
    """
    sections: dict[str, str | None] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    onset: str | None = ""
    omitted: list[tuple[str, set, str]] = field(default_factory=list)
    stray: bool = False


def value_of(text: str) -> str:
    """精确模板占位符转空串；“无/否认/暂无”仍是医生书写的有效值。"""
    text = text.strip()
    return "" if text in {"[未填写，需补充]", "[未填写,需补充]", "[未测]", "未记录"} else text


def split_labeled(text: str, labels: tuple[str, ...]) -> dict[str, str]:
    """只在行首切已知子标签，保留跨行内容并拒绝重复；未知前导内容不能丢弃。"""
    if not value_of(text):
        return {}
    pattern = re.compile(r"(?m)^[ \t]*(" + "|".join(map(re.escape, labels)) + r")[：:][ \t]*")
    matches = list(pattern.finditer(text))
    if not matches or value_of(text[:matches[0].start()]):
        raise ProjectionError("HIS回写失败：复合章节格式无法可靠识别，请核对规范字段标签")
    result = {}
    for i, match in enumerate(matches):
        label = match[1]
        if label in result:
            raise ProjectionError("HIS回写失败：复合章节包含重复字段")
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        result[label] = value_of(text[match.end():end])
    return result


def split_sections(record_type: str, text: str) -> SplitResult:
    """识别十类规范正文及其页眉；局部问题只记入结果，整篇认不出一个规范章节才抛错。"""
    if record_type not in TEMPLATES or not isinstance(text, str) or not text.strip():
        raise ProjectionError("HIS回写失败：文书类型或正文格式不受支持")
    template = TEMPLATES[record_type]
    flat = tuple(template) if record_type in {"course_record", "senior_round", "op_record"} else ()
    labels = flat + FOOTERS.get(record_type, ())
    extra = r"|^[ \t]*(?P<flat>" + "|".join(map(re.escape, labels)) + r")[：:][ \t]*" if labels else ""
    pattern = re.compile(r"^[ \t]*【(?P<bracket>[^】]+)】[ \t]*" + extra, re.M)
    matches = list(pattern.finditer(text))
    if not matches:
        raise ProjectionError("HIS回写失败：未识别规范文书章节")
    result = SplitResult()
    header = text[:matches[0].start()].strip()
    if record_type in {"outpatient", "emergency"}:
        if header:
            match = re.fullmatch(r"就诊时间[：:]([^\n]*)[ \t　]+病发时间[：:]([^\n]*)", header)
            if match:
                result.onset = value_of(match[2])
            else:
                # 页眉拆不开：病发时间缺省（不发空串清空 HIS），页眉内容只随全文。
                result.onset, result.stray = None, True
                result.omitted.append(("页眉", {"onset_time"}, "门急诊页眉格式无法识别"))
    elif header and header != TITLES.get(record_type):
        title = {"course_record": "病程记录", "senior_round": "上级医师查房记录", "post_op_record": "术后病程记录"}.get(record_type)
        # 只允许模板中的日期、时点、术后天数及查房医师行；不吞掉其他前导正文。
        first, *rest = header.splitlines()
        allowed = title and re.fullmatch(r"[\d_年月日时分 :：/\-]+" + title + r"(?:（术后第[\d_]+天）)?", first)
        if not allowed or len(rest) > 1 or (rest and not re.fullmatch(r"查房医师[：:][^\n]+", rest[0])):
            # 住院页眉本身不对应回写字段，但其中的文字无法归属，按「有无法归属内容」处理。
            result.stray = True
            result.omitted.append(("页眉", set(), "住院文书页眉格式无法识别"))
    for i, match in enumerate(matches):
        name = match.group("bracket") or match.group("flat")
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        # 系统自身追加的全文专属章节（如追问补充）对所有文书放行；投影阶段按「无对应字段」跳过。
        if (name not in template and name not in FOOTERS.get(record_type, ())
                and name not in FULLTEXT_ONLY_SECTIONS):
            # 模板外章节：内容只随全文回写。称谓不记医生自拟的标题，避免把正文写进冻结快照。
            result.stray = True
            result.omitted.append(("模板外章节", set(), "存在模板外的自定义章节，内容只随全文回写"))
            continue
        if name in result.sections:
            # 同名章节出现多次：不猜用哪一节，两处都作废。
            result.sections[name] = None
            result.reasons[name] = "存在重复章节"
            continue
        if "【" in body or "】" in body:
            # 【】错位时本节边界不可信，且别的章节可能藏在本节里，同时记为有无法归属内容。
            result.sections[name] = None
            result.reasons[name] = "章节标记不完整或位置有歧义"
            result.stray = True
            continue
        result.sections[name] = value_of(body)
    if not any(name in template for name in result.sections):
        # 一个模板章节都没认出来（如通篇自拟标题）：无从逐字段拆分，整体按只回写全文处理。
        raise ProjectionError("HIS回写失败：未识别规范文书章节")
    return result


def parse_vitals(text: str) -> dict[str, str]:
    """完整消费规范体征行，缺失值先标空；输出层按协议省略空值，BP不会误认成P。"""
    result = dict.fromkeys(VITAL_FIELDS, "")
    if not value_of(text):
        return result
    # 系统自己喂给模型的体征前缀写的是下标「SpO₂」（ai_utils.compose_physical_exam），模型照抄进
    # 正文；此前这里只认「SpO2」，医生一填血氧，HIS 来源接诊就签不了（2026-11-27 体检实锤）。
    text = text.replace("SpO₂", "SpO2")
    patterns = {
        "T": ("temperature", r"℃|°C|度"), "P": ("pulse", r"次/分|次/min|bpm"),
        "R": ("respiration", r"次/分|次/min"), "SpO2": ("spo2", r"%"),
        "身高": ("height", r"cm"), "体重": ("weight", r"kg"),
    }
    # 数值位允许「__」：同一前缀函数在血压只填了一侧时写成 BP:120/__mmHg，是系统自己的占位写法。
    number = r"(?:\d+(?:\.\d+)?|__)"
    token = re.compile(r"(T|P|R|BP|SpO2|身高|体重)[：:]\s*(\[未测\]|" + number + r"(?:\s*/\s*" + number + r")?)([^\s]*)")
    seen = set()
    cursor = 0
    for match in token.finditer(text):
        if text[cursor:match.start()].strip():
            raise ProjectionError("HIS回写失败：生命体征含未识别内容")
        key, raw, unit = match.groups()
        if key in seen:
            raise ProjectionError("HIS回写失败：生命体征标签重复")
        seen.add(key)
        cursor = match.end()
        if raw == "[未测]":
            if unit:
                raise ProjectionError("HIS回写失败：生命体征占位格式不正确")
            continue
        if key == "BP":
            if not re.fullmatch(number + r"\s*/\s*" + number, raw) or unit not in {"", "mmHg"}:
                raise ProjectionError("HIS回写失败：血压格式无法可靠拆分")
            # 「__」一侧即未测：留空，输出层按「未测不下发」省略，不影响另一侧的实测值。
            result["bp_systolic"], result["bp_diastolic"] = [
                "" if v.strip() == "__" else v.strip() for v in raw.split("/")]
        else:
            field, units = patterns[key]
            if "/" in raw or "__" in raw or (unit and not re.fullmatch(units, unit)):
                raise ProjectionError("HIS回写失败：生命体征数值或单位无法识别")
            result[field] = raw
    if not seen or text[cursor:].strip():
        raise ProjectionError("HIS回写失败：生命体征格式无法识别")
    return result
