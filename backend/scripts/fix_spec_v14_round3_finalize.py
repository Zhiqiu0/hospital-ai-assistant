# -*- coding: utf-8 -*-
"""v1.4 规范第三轮修订（2026-12-04，联调中定下的三项约定写回文档）。幂等，可重跑。

  ① 已定稿拒收码 40901：2.5「病历状态」由「可拒绝或按新版本处理（联调约定）」改为明确约定；
     错误码表新增 40901 一行。
  ② 部分拆分 + record_complete：2.5 字段语义里「正文无法拆分时四项整体缺省、只发全文」改为
     「拆不出的项缺省、其余照发，并以 record_complete 标明是否完整」；3.2 表新增 record_complete 行；
     is_tcm 注明无法判断时缺省。
  ③ 刷新补发：7.4 补发与去重补一句「写入已成功、仅刷新未应答时只补发 record_refresh」。
对厂商均为向后兼容的增量（2.5 约定未识别字段一律忽略），不需要贵方改代码。
用法：python scripts/fix_spec_v14_round3_finalize.py
"""
import copy
import sys
from pathlib import Path

import docx

sys.stdout.reconfigure(encoding="utf-8")
DOC = Path(__file__).resolve().parents[2] / "docs" / "MediScribe_HIS接口规范_v1.4_单通道.docx"
log: list[str] = []

OLD_STATUS = "HIS 可拒绝或按新版本处理（联调约定）"
NEW_STATUS = ("▲ HIS 请拒绝覆盖，在该条 record_writeback 的 ack 中回 code=40901、message「病历已签名」；"
              "我方收到 40901 即不再重发，并提示医生在 HIS 内处理（如需更正走 HIS 自身的修订流程）")
OLD_DEGRADE = ("▲ 个别病历正文无法可靠拆分时，record / vitals / diagnoses / is_tcm 四项整体缺省、仅下发 full_text，"
               "此时请以 full_text 为准，缺省项不更新。")
NEW_DEGRADE = ("▲ 报文带 record_complete（bool）：true 表示结构化字段完整；false 表示正文中有部分内容未能可靠拆分——"
               "拆不出的那些 record 字段（以及拆不出的 vitals / diagnoses / is_tcm）在报文中整体缺省、绝不下发空串，"
               "其余能拆的照常下发；此时请以 full_text 为准，缺省项不更新。正文完全无法识别时只下发 full_text。")
REFRESH_NOTE = ("另：若贵方已对 record_writeback 回 code=0、仅 record_refresh 未应答，"
                "我方补发时只重发 record_refresh，不会重发整份病历。")


def _set_cell(cell, text):
    """单元格整体改写：保留首个 run 的格式，清空其余 run。"""
    p = cell.paragraphs[0]
    p.runs[0].text = text
    for r in p.runs[1:]:
        r.text = ""


def _clone_row_after(row, values):
    """复制一行（保留格式）插到该行之后，并按 values 逐格改写。"""
    new_tr = copy.deepcopy(row._tr)
    row._tr.addnext(new_tr)
    new_row = docx.table._Row(new_tr, row._parent)
    for cell, value in zip(new_row.cells, values):
        _set_cell(cell, value)


def main() -> int:
    doc = docx.Document(str(DOC))
    paras = doc.paragraphs

    # ① 2.5 病历状态
    p = next(p for p in paras if p.text.startswith("病历状态："))
    for r in p.runs:
        if OLD_STATUS in r.text:
            r.text = r.text.replace(OLD_STATUS, NEW_STATUS)
            log.append("2.5 病历状态改为 40901 明确约定")

    # ② 2.5 字段语义里的降级说明
    p = next(p for p in paras if p.text.startswith("▲ 字段语义："))
    for r in p.runs:
        if OLD_DEGRADE in r.text:
            r.text = r.text.replace(OLD_DEGRADE, NEW_DEGRADE)
            log.append("2.5 降级说明改为部分拆分 + record_complete")

    # ③ 7.4 补发与去重
    p = next(p for p in paras if p.text.startswith("▲ 补发与去重"))
    if REFRESH_NOTE not in p.text:
        p.runs[-1].text += REFRESH_NOTE
        log.append("7.4 补发补一句只补发刷新")

    # ② A.2 示例补 record_complete（开发者照示例写，示例必须与正文一致）
    p = next(p for p in paras if '"is_tcm": false, "status": "draft",' in p.text and "full_text" in p.text)
    for r in p.runs:
        if '"is_tcm": false, "status": "draft",' in r.text and "record_complete" not in p.text:
            r.text = r.text.replace('"is_tcm": false, "status": "draft",',
                                    '"is_tcm": false, "status": "draft", "record_complete": true,')
            log.append("A.2 示例补 record_complete")

    # 表格：错误码表加 40901；3.2 表加 record_complete、is_tcm 注明可缺省
    all_text = "".join(c.text for tb in doc.tables for r in tb.rows for c in r.cells)
    for tb in doc.tables:
        for row in list(tb.rows):
            key = row.cells[0].text
            if key == "40007" and "40901" not in all_text:
                _clone_row_after(row, ["40901", "▲ 病历已在 HIS 定稿（医生已签名），拒绝覆盖——仅用于贵方对 "
                                                "record_writeback 的 ack；我方收到后不再重发"])
                log.append("错误码表新增 40901")
            if key == "is_tcm" and "无法判断时缺省" not in row.cells[3].text:
                _set_cell(row.cells[3], "是否中医病历（正文无法判断时缺省，见 2.5）")
                if "record_complete" not in all_text:
                    _clone_row_after(row, ["record_complete", "bool", "否",
                                           "▲ 结构化字段是否完整：false 时部分字段缺省，以 full_text 为准（见 2.5）", "—"])
                    log.append("3.2 表新增 record_complete")
                log.append("3.2 表 is_tcm 注明可缺省")

    doc.save(str(DOC))
    print("\n".join(log) if log else "（无改动，已是目标状态）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
