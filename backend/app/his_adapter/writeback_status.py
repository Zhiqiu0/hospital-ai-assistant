"""回写展示状态口径（his_adapter/writeback_status.py）

2026-12-04 从 api/v1/his_queue.py（超 250 行）拆出，并新增按文书下发状态：
  - worst_writeback_status：接诊的展示状态 = 各文书状态里最差的一档；
  - writeback_record_statuses：各文书状态 {record_type:record_no: status}，今日队列
    下发给前端，前端收到带 record_key 的实时事件时只更新那一份，展示仍取最差。
前端 frontend/src/hooks/hisWritebackStatus.ts 的最差顺序必须与这里保持一致。
"""

# 回写失败状态按严重度排序（越靠前越该让医生先看到）
_WB_FAILURE_ORDER = ("write_failed", "refresh_failed", "error", "skipped")


def worst_writeback_status(his_ref: dict) -> str | None:
    """接诊的回写展示状态：文书级状态里挑最差的一档（2026-08-29 粒度下沉）。

    住院多文书各有独立状态：只要有一份失败就展示失败（按严重度取最差），
    全成功才展示 success；没有任何文书级状态时回落接诊级旧摘要（存量兼容）。
    最差顺序：write_failed > refresh_failed > error > skipped > his_finalized > success。
    """
    statuses = set(writeback_record_statuses(his_ref).values())
    for bad in _WB_FAILURE_ORDER:
        if bad in statuses:
            return bad
    # HIS 已定稿拒收（40901）：不是故障、不会重试，但也不能显示成成功——
    # 住院多文书里只要有一份被 HIS 拒收覆盖，医生就该在队列里看到（2026-12-04）。
    if "his_finalized" in statuses:
        return "his_finalized"
    if "success" in statuses:
        return "success"
    return (his_ref.get("writeback") or {}).get("status")


def writeback_record_statuses(his_ref: dict) -> dict[str, str]:
    """各文书的回写状态 {record_type:record_no: status}；没有状态的条目不列。"""
    wbr = his_ref.get("writeback_records") or {}
    return {key: (e or {}).get("status") for key, e in wbr.items() if (e or {}).get("status")}
