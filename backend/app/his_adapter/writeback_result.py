"""回写结果模型与公共判定（his_adapter/writeback_result.py）

2026-12-04 从 writeback_sender.py（448 行超标）按职责拆出：HTTP 通道、WS 通道、
状态落库、只补刷新各自成模块，它们共同依赖的「结果对象 + code 归一 + 定稿拒收判定」
放在这里，避免模块之间互相 import 绕圈。对外导入面不变：
`from app.his_adapter.writeback_sender import WritebackResult` 照常可用（门面再导出）。
"""
from dataclasses import dataclass
from typing import Optional

from app.his_adapter import ws_protocol as wp

# HIS「已定稿拒收」后的文书状态（2026-12-04 与厂商约定）：
# 医生已在 HIS 里把这次就诊的病历签名定稿，HIS 不覆盖、回 code=40901。
# 这不是故障——对账不重投、不计耗尽、不打 error 告警，只把结果告诉医生。
STATUS_HIS_FINALIZED = "his_finalized"


@dataclass
class WritebackResult:
    """回写结果。

    status 取值：
      success        写入 + 刷新均成功
      skipped        WS 与 HTTP 都不可用，安全空跑（连接恢复后对账会补）
      write_failed   写入失败（网络异常 / HIS 拒收），对账整份重投
      refresh_failed 写入已成功、只是刷新没成功，对账只补发刷新
      his_finalized  HIS 已签名定稿拒收（code=40901），不重投
      error          本地异常（如正文投影失败）
    """

    ok: bool
    status: str
    message: str = ""
    his_doc_id: Optional[str] = None
    http_status: Optional[int] = None
    # 该结果对应的文书状态键 record_type:record_no（与 writeback_records 条目键一致）。
    # sender / 只补刷新落库后填上，派发事件据此告诉前端是哪份文书的结果；
    # 拿不到（无文书标识、异常）时为 None，事件里缺省该字段（2026-12-04）。
    record_key: Optional[str] = None


def _coerce_code(raw) -> int:
    """把 HIS 回的 code 归一成 int，认不出按失败（-1）处理。

    厂商回 "code": "0"（字符串）很常见——弱类型语言或直接透传数据库列都会这样。
    HTTP 通道本来就做了归一，WS 通道（本期实际通道）此前是裸比较，同一个响应
    HTTP 判成功、WS 判失败：病历其实已写进 HIS，我方却标记回写失败并交给对账
    补投，补投用新 msg_id，只能靠厂商的业务幂等键兜住，一旦对方实现有偏差
    HIS 病案里就多出一份。两处统一走这里。
    """
    try:
        return int(raw)
    except (ValueError, TypeError):
        return -1


def finalized_result(message: str, **kw) -> WritebackResult:
    """组装「HIS 已定稿拒收」结果（WS / HTTP 两条通道共用同一口径）。

    message 带上 HIS 给的原因（没给就用约定文案），医生工作台据此显示黄色提示。
    kw 透传 http_status 等通道特有字段。
    """
    reason = message or wp.ERROR_TEXT[wp.CODE_HIS_FINALIZED]
    return WritebackResult(
        ok=False, status=STATUS_HIS_FINALIZED,
        message=f"HIS 病历已签名定稿，未覆盖（code={wp.CODE_HIS_FINALIZED} {reason}）",
        **kw,
    )
