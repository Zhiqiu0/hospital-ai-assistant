# -*- coding: utf-8 -*-
"""v1.4 规范第二轮勘误（2026-12-04，发厂商前整体对账后）。幂等，可重跑。

对账方法：逐条对照线上代码与一份线上真实回写报文。修正以下与实际行为不一致处
（厂商正要写回写接收与 ack，以下每条都可能让对方写出跑不通的代码）：
  ① 2.5 字段语义写「本期不使用空串、字段为空即不下发」，实际 record 按文书类型全量
     下发、无内容字段为 ""（record_projection: dict.fromkeys(VISIT_FIELDS, "")）；
     另补「正文无法拆分时只发 full_text」的降级行为（PR#323）。A.2 示例补两个空串字段。
  ② ack 信封的 timestamp / msg_id 必须是 JSON 字符串，写成数字整条丢弃
     （ws_protocol.WsEnvelope 为 str 字段）；成败只看 code 不看 message。
     2.2 与 7.3 参数表的 timestamp 补「字符串」。
  ③ 3.2 表 record_no 实际恒下发；meta.doctor_code 实际取签发医生工号，可能与推送工号不同。
  ④ A.4 我方 ack 示例补 data（实际带 visit_id / encounter_id）。
  ⑤ 错误码表 40002 / 40005 措辞与实际对齐。
  ⑥ v1.5 增补说明引用的「v1.4 规范表 11」在 v1.4 里没有编号，改为文字定位。
用法：python scripts/fix_spec_v14_round2_writeback.py
"""
import copy
import sys
from pathlib import Path

import docx
from docx.text.paragraph import Paragraph

sys.stdout.reconfigure(encoding="utf-8")
DOCS = Path(__file__).resolve().parents[2] / "docs"
V14 = DOCS / "MediScribe_HIS接口规范_v1.4_单通道.docx"
V15 = DOCS / "MediScribe_HIS接口规范_v1.5_增补说明.docx"
log: list[str] = []

OLD_EMPTY = "另：MediScribe 本期不使用空串语义——字段为空即不下发；如需清空 HIS 中某项，请在 HIS 侧人工编辑。"
NEW_EMPTY = ("另：record 是本份文书的全量快照——按病历类型固定下发全部字段，本次正文中没有内容的字段下发空串（\"\"），"
             "表示本份文书该项为空，请按清空处理，且只用于更新本份文书（visit_id + record_type + record_no）自身的内容；"
             "vitals 只下发有实测值的项，未测项缺省、不清空 HIS 已有测量值。"
             "▲ 个别病历正文无法可靠拆分时，record / vitals / diagnoses / is_tcm 四项整体缺省、仅下发 full_text，"
             "此时请以 full_text 为准，缺省项不更新。")
ACK_NOTE = ("▲ 注意：信封里的 timestamp、msg_id 必须是 JSON 字符串（带引号），写成数字"
            "（如 Java / C# 把 long 直接序列化）会被判为信封不合法，整条 ack 丢弃。"
            "判断成败只看 code（0 为成功），不要比对 message 文字——例如同一条接诊推送超时重发时，"
            "我方回 code=0、message 为「重复消息，此前已处理」。")


def _replace_in_runs(p, old, new) -> bool:
    """在单个 run 内做精确替换（本文档相关文字均未跨 run），返回是否替换成功。"""
    for r in p.runs:
        if old in r.text:
            r.text = r.text.replace(old, new)
            return True
    return False


def _set_cell(cell, text) -> None:
    """单元格整体改写：保留首个 run 的格式，清空其余 run。"""
    p = cell.paragraphs[0]
    p.runs[0].text = text
    for r in p.runs[1:]:
        r.text = ""


def fix_v14() -> None:
    doc = docx.Document(str(V14))
    paras = doc.paragraphs

    # ① 2.5 空串语义
    p = next(p for p in paras if p.text.startswith("▲ 字段语义："))
    if OLD_EMPTY in p.text and _replace_in_runs(p, OLD_EMPTY, NEW_EMPTY):
        log.append("2.5 空串语义改为与实际一致，并补降级只发全文的说明")

    # ① A.2 示例补两个空串字段
    p = next(p for p in paras if '"treatment_plan": "门诊对症处理，多饮水休息。"' in p.text)
    old = '"treatment_plan": "门诊对症处理，多饮水休息。"'
    new = old + ',\n    "family_history": "",\n    "precautions": ""'
    if '"family_history": ""' not in p.text and _replace_in_runs(p, old, new):
        log.append("A.2 示例补空串字段")

    # ② 7.4 应答后插一段注意事项（复制应答段格式）
    ack_p = next(p for p in paras if p.text.startswith("▲ 应答（ack）："))
    if not any(q.text.startswith("▲ 注意：信封里的 timestamp、msg_id") for q in paras):
        new_p = copy.deepcopy(ack_p._p)
        ack_p._p.addnext(new_p)
        para = Paragraph(new_p, ack_p._parent)
        for r in para.runs[1:]:
            r._r.getparent().remove(r._r)
        para.runs[0].text = ACK_NOTE
        log.append("7.4 补 timestamp/msg_id 须为字符串、成败只看 code")

    # ② 2.2 与 7.3 参数表的 timestamp 类型
    for tbl in doc.tables:
        for row in tbl.rows:
            cells = row.cells
            if cells[0].text == "timestamp" and cells[-1].text == "13 位毫秒时间戳":
                _set_cell(cells[-1], "13 位毫秒时间戳，字符串类型（带引号），如 \"1770000000000\"")
                log.append("参数表 timestamp 补字符串类型")

    # ③ 3.2 表 record_no / meta.doctor_code；⑤ 错误码表
    for tbl in doc.tables:
        for row in tbl.rows:
            cells = row.cells
            key = cells[0].text
            if key == "record_no" and "可空" in cells[3].text:
                _set_cell(cells[2], "是")
                _set_cell(cells[3], "▲ 文书序号，我方恒下发（门诊/急诊恒为 \"1\"，住院同类文书递增），"
                                    "与 visit_id、record_type 共同构成幂等键（见 2.5）")
                log.append("3.2 表 record_no 改为恒下发")
            if key == "meta.doctor_code" and "取自 3.1" in cells[3].text:
                _set_cell(cells[3], "▲ 签发该份病历的医生工号（一般即 3.1 接诊推送的 doctor_code；"
                                    "医生登记了多个工号或由其他医生签发时可能不同；取不到时缺省）。"
                                    "请勿以此字段与就诊医生做强校验")
                log.append("3.2 表 meta.doctor_code 说明改为签发医生工号")
            if key == "40002" and cells[1].text == "时间戳过期/重放":
                _set_cell(cells[1], "时间戳过期或非法（超出 ±5 分钟窗口）")
                log.append("错误码 40002 措辞")
            if key == "40005" and "不会出现" not in cells[1].text:
                _set_cell(cells[1], "visit_id 无法关联到就诊（WebSocket 通道下不会出现）")
                log.append("错误码 40005 注明 WS 下不出现")

    # ④ A.4 我方 ack 示例补 data
    p = next(p for p in paras if '"ack_msg_id": "his-20260514-0001"' in p.text)
    old = '"trace_id": "…", "ack_msg_id": "his-20260514-0001"'
    new = '"trace_id": "…",\n    "data": { "visit_id": "…", "encounter_id": "…" }, "ack_msg_id": "his-20260514-0001"'
    if '"encounter_id"' not in p.text and _replace_in_runs(p, old, new):
        log.append("A.4 我方 ack 示例补 data")

    doc.save(str(V14))


def fix_v15() -> None:
    doc = docx.Document(str(V15))
    old, new = "v1.4 规范表 11 曾注明", "v1.4 规范第 3.2 节「诊断说明」与第 4 章曾注明"
    for p in doc.paragraphs:
        if old in p.text and _replace_in_runs(p, old, new):
            log.append("v1.5 引用位置改为文字定位")
    doc.save(str(V15))


if __name__ == "__main__":
    fix_v14()
    fix_v15()
    print("\n".join(log) if log else "（无改动，已是目标状态）")
