# -*- coding: utf-8 -*-
"""v1.4 规范勘误（2026-12-04，HIS 联调第二次真实回写后）。幂等，可重跑。

① 附录 A.4 示例 app_id 写成两个值（我方消息 "mediscribe"、贵方消息 "his_wanda"），
   与正文 2.2 / 7.2「全程只一套凭证，握手与双向消息签名都用它」矛盾。我方对上行
   ack 强制校验 app_id，贵方照示例填自己的标识会被判 40003 静默丢弃——表现为
   「我明明回了 ack，对方却一直重发后断开」。四处统一改为我方分配的 appId
   （his-pushi-01），并在示例后补一句说明。
② 第 3.2 节诊断说明段与第 4 章表 11 仍写「不下发 code / code_type」，已被 v1.5
   增补说明取代（现已下发编码）。原文保留，句末追加指向 v1.5 的更新说明，
   避免只拿到本份文档的研发按旧口径开发。
③ 版本行日期更新为本次勘误日期，让对方能区分新旧文件。

用法：python scripts/fix_spec_v14_a4_appid.py
"""
import copy
import sys
from pathlib import Path

import docx

sys.stdout.reconfigure(encoding="utf-8")
DOC = Path(__file__).resolve().parents[2] / "docs" / "MediScribe_HIS接口规范_v1.4_单通道.docx"
APP_ID = "his-pushi-01"  # 我方分配给厂商的唯一 appId（标识，不是密钥）
OLD_IDS = ('"app_id": "his_wanda"', '"app_id": "mediscribe"')
NEW_ID = f'"app_id": "{APP_ID}"'
NOTE = (f"▲ 2026-12-04 勘误：以上示例中双方消息的 app_id 均为我方分配给贵方的同一个 appId"
        f"（即 \"{APP_ID}\"），签名也用同一个 appSecret——全程只有这一套凭证（见 2.2、7.2）。"
        "此前示例把两方写成了不同的值，是我方笔误；ack 的 app_id 若填其他值，我方会按 appId 无效丢弃。")
CODE_NOTE = "（▲ 2026-12-04 更新：编码现已随回写下发，字段说明以《v1.5 增补说明》为准。）"
VERSION_LINE = "版本 v1.4（2026-12-04 勘误版）　|　日期：2026-12-04"
log: list[str] = []


def main() -> int:
    doc = docx.Document(str(DOC))
    paras = doc.paragraphs

    # ① 附录 A.4：按 run 精确替换（各 app_id 都完整落在单个 run 内，不会跨 run）
    a4 = [p for p in paras if '"type": "encounter_admit"' in p.text or '"type": "record_writeback"' in p.text]
    a4 = [p for p in a4 if "app_id" in p.text]
    for p in a4:
        for r in p.runs:
            for old in OLD_IDS:
                if old in r.text:
                    r.text = r.text.replace(old, NEW_ID)
                    log.append(f"A.4 示例 app_id 更正：{old} → {NEW_ID}")
    leftover = [p.text for p in paras if any(o in p.text for o in OLD_IDS)]
    if leftover:
        print("仍有未替换的旧 app_id（可能跨 run），请人工检查：", leftover)
        return 1

    # ① 补说明段：复制 A.4 小节里的正文说明段格式，插在最后一个示例块之后
    if not any(p.text.startswith("▲ 2026-12-04 勘误：以上示例") for p in paras):
        last_block = [p for p in paras if '"type": "record_writeback"' in p.text and "app_id" in p.text][-1]
        template = next(p for p in paras if p.text.startswith("病历回写（我方"))
        new_p = copy.deepcopy(template._p)
        last_block._p.addnext(new_p)
        para = docx.text.paragraph.Paragraph(new_p, last_block._parent)
        for r in para.runs[1:]:
            r._r.getparent().remove(r._r)
        para.runs[0].text = NOTE
        log.append("A.4 示例后补充 app_id 说明段")

    # ② 诊断编码过时表述：句末追加指向 v1.5 的更新说明（不删原文）
    targets = [p for p in paras if p.text.startswith("▲ 诊断说明：MediScribe 当前阶段以诊断名称")]
    for tbl in doc.tables:
        for row in tbl.rows:
            for cell in row.cells:
                targets += [p for p in cell.paragraphs if "不下发 code / code_type" in p.text]
    for p in targets:
        if CODE_NOTE not in p.text and p.runs:
            p.runs[-1].text += CODE_NOTE
            log.append(f"诊断编码说明追加 v1.5 指引：{p.text[:24]}…")

    # ③ 版本行
    ver = next(p for p in paras if p.text.startswith("版本 v1.4"))
    if ver.text != VERSION_LINE:
        ver.runs[0].text = VERSION_LINE
        for r in ver.runs[1:]:
            r.text = ""
        log.append("版本行更新为勘误版日期")

    doc.save(str(DOC))
    print("\n".join(log) if log else "（无改动，已是目标状态）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
