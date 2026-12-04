"""回写派发（his_adapter/writeback_dispatch.py）

2026-08-11 业务联动冲刺：医生签发病历后自动回写 HIS，替代原先的手动端点。

为什么要「派发」而不是就地执行：
  生产 2 个 uvicorn worker，厂商 WS 长连接只挂在其中一个进程的 his_ws_manager
  里；签发请求（HTTP）可能落在另一个 worker——就地执行会误判「WS 未连接」。
  流程：
    1. 签发 worker 本地有 WS 连接 → 直接执行（最常见，单 worker 开发环境必走）
    2. 本地没有 → 经事件总线广播回写指令，各 worker 收到后「有连接者抢占执行」
       （来源诊室连接所在 worker 优先 0.5s，回写路由尽量回到原诊室）
    3. 广播后 3s 无人抢占（全院 WS 都断了）→ 本地兜底执行，走 HTTP 回落或
       skipped，把结果如实告知医生
  无论谁执行，结果都发布到医生的事件频道，工作台 SSE 弹「回写成功/失败」。

指令分两种（2026-12-04）：整份回写（默认）与「只补刷新」（refresh_only=True，
针对 refresh_failed 的文书，执行端调 send_refresh_only，不再重发整份病历）。
广播指令里的 refresh_only 字段即区分标记；旧版本 worker 发来的指令没有这个字段，
按整份回写处理（与旧行为一致）。

启动：main.py lifespan 里每个 worker 起一个 consumer_loop 常驻任务。
"""
import asyncio
import logging
import uuid

from app.his_adapter.event_bus import his_event_bus
from app.his_adapter.ws_manager import his_ws_manager

logger = logging.getLogger(__name__)

WB_CMD_CHANNEL = "his:wb:cmd"     # 回写指令广播频道（所有 worker 订阅）
CLAIM_TTL = 120                    # 抢占标记有效期（秒）：覆盖最坏 WS 重发耗时
CLAIM_WAIT_SECONDS = 3.0           # 派发方等待抢占的时长，超时本地兜底
PREFER_DELAY_SECONDS = 0.5         # 非来源诊室 worker 的让位延迟


async def dispatch_writeback(
    encounter_id: str, doctor_id: str, visit_no: str,
    record_id: str | None = None,
    refresh_only: bool = False,
) -> None:
    """签发钩子入口（asyncio.create_task 调用，不阻塞签发响应）。

    Args:
        encounter_id: 接诊 ID
        doctor_id:    签发医生 ID（回写结果推送目标）
        visit_no:     就诊流水号（用于优先路由回来源诊室）
        record_id:    要回写的那份文书（2026-08-29 粒度下沉：签发/修订钩子
                      精确传本次那份；None 保持旧"最新已签发优先"行为）
        refresh_only: True=只补发刷新（文书 refresh_failed 时由对账/手动重试传入）
    """
    try:
        req_id = uuid.uuid4().hex
        # 本 worker 持有「该就诊的来源连接」才直接执行（2026-12-04 生产实测修正）：
        # 原先只要本 worker 有任意连接就就地执行，而来源连接若在另一个 worker，
        # 回写就发到了本 worker 上不相干的诊室连接（实测：推送患者的那台收不到，
        # 别的诊室收到）。现在本地没有来源连接时一律广播，来源 worker 优先抢占
        # （其余有连接的 worker 让位 0.5s 兜底），3s 无人抢再本地兜底。
        # visit_no 为空（无从定位来源）时保持旧行为：本地有连接就直接执行。
        if his_ws_manager.has_connection() and (
            not visit_no or his_ws_manager.has_visit(visit_no)
        ):
            # 本 worker 就是来源连接所在处：直接执行（不广播，无重复执行风险）
            await _execute_and_report(encounter_id, doctor_id, record_id,
                                      refresh_only=refresh_only)
            return
        await his_event_bus.publish(WB_CMD_CHANNEL, {
            "req_id": req_id,
            "encounter_id": encounter_id,
            "doctor_id": doctor_id,
            "visit_no": visit_no,
            "record_id": record_id,
            # 「只补刷新」标记：执行端据此选 send_refresh_only 还是整份 send_writeback
            "refresh_only": bool(refresh_only),
        })
        await asyncio.sleep(CLAIM_WAIT_SECONDS)
        # 本地兜底也用原子抢占（2026-08-11 审计修复）：原先用 is_claimed 只读判断，
        # 与"慢 worker 刚 try_claim 成功但还没执行完"之间存在双执行窗口，HIS 会收到
        # 两次写入。改为 try_claim——抢到才兜底执行，与消费方统一以 SET NX 为唯一门槛。
        if await his_event_bus.try_claim(f"his:wb:claim:{req_id}", CLAIM_TTL):
            logger.warning("his_wb.dispatch: 无 worker 抢占，本地兜底 encounter=%s",
                           encounter_id)
            await _execute_and_report(encounter_id, doctor_id, record_id,
                                      refresh_only=refresh_only)
    except Exception:
        # 后台任务的异常没人 await，必须自己兜住记日志，绝不静默丢
        logger.exception("his_wb.dispatch: 派发异常 encounter=%s", encounter_id)


async def consumer_loop() -> None:
    """回写指令消费循环（每个 worker 一个常驻任务，main.py lifespan 启动）。"""
    from app.his_adapter.event_bus import PUMP_DEAD_SENTINEL

    while True:
        try:
            async with his_event_bus.subscription(WB_CMD_CHANNEL) as q:
                while True:
                    cmd = await q.get()
                    # 泵死哨兵（2026-08-11 审计修复）：Redis 断连使泵退出、指令永久停投，
                    # 消费循环会永久失聪。收到哨兵即跳出内层重建订阅（Redis 恢复后重订成功），
                    # 让回写指令重新可达。
                    if cmd.get("type") == PUMP_DEAD_SENTINEL:
                        logger.warning("his_wb.consumer: 事件泵终止，5s 后重建订阅")
                        break
                    # 每条指令独立任务处理，慢回写不阻塞后续指令。
                    # 用 bg_tasks.spawn 持引用防 GC 中途取消（2026-08-11 审计延期项）。
                    from app.his_adapter.bg_tasks import spawn
                    spawn(_maybe_execute(cmd), name=f"wb_exec:{cmd.get('req_id', '')}")
            await asyncio.sleep(5)  # break 出来后先退避再重建，避免 Redis 未恢复时空转
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("his_wb.consumer: 订阅循环异常，5s 后重建")
            await asyncio.sleep(5)


async def _maybe_execute(cmd: dict) -> None:
    """收到回写指令：有 WS 连接才参与抢占，来源诊室所在 worker 优先。"""
    try:
        if not his_ws_manager.has_connection():
            return  # 本 worker 没有厂商连接，让位
        visit_no = str(cmd.get("visit_no") or "")
        if visit_no and not his_ws_manager.has_visit(visit_no):
            # 不是来源诊室所在 worker：稍让 0.5s，让来源 worker 先抢
            await asyncio.sleep(PREFER_DELAY_SECONDS)
        if not await his_event_bus.try_claim(
            f"his:wb:claim:{cmd.get('req_id', '')}", CLAIM_TTL
        ):
            return  # 别的 worker 已抢到
        await _execute_and_report(str(cmd.get("encounter_id", "")),
                                  str(cmd.get("doctor_id", "")),
                                  cmd.get("record_id") or None,
                                  refresh_only=bool(cmd.get("refresh_only")))
    except Exception:
        logger.exception("his_wb.consumer: 指令处理异常 cmd=%s", cmd.get("req_id"))


async def _execute_and_report(
    encounter_id: str, doctor_id: str, record_id: str | None = None,
    refresh_only: bool = False,
) -> None:
    """执行回写并把结果发布到医生事件频道（SSE 弹提示）。

    refresh_only=True 时只补发刷新（send_refresh_only 内部遇到缺信息/状态已变
    会自行退回整份回写）；否则整份回写。
    """
    from app.database import AsyncSessionLocal
    from app.his_adapter.writeback_sender import send_refresh_only, send_writeback

    record_key = None  # 文书状态键：拿不到（异常/无文书标识）时事件里缺省
    try:
        async with AsyncSessionLocal() as db:
            if refresh_only:
                result = await send_refresh_only(db, encounter_id, record_id)
            else:
                result = await send_writeback(db, encounter_id, record_id=record_id)
        ok, status, message = result.ok, result.status, result.message
        record_key = result.record_key
    except Exception as exc:
        logger.exception("his_wb.execute: 回写异常 encounter=%s", encounter_id)
        ok, status, message = False, "error", str(exc)

    logger.info("his_wb.execute: encounter=%s status=%s ok=%s refresh_only=%s",
                encounter_id, status, ok, refresh_only)
    event = {
        "type": "writeback_result",
        "encounter_id": encounter_id,
        "ok": ok,
        # success / skipped / write_failed / refresh_failed / his_finalized / error
        # （his_finalized=HIS 已签名定稿拒收，ok=False，前端显示黄色提示）
        "status": status,
        "message": message,
    }
    if record_key:
        # 哪份文书的结果（2026-12-04）：住院多文书时前端按「接诊+文书」去重通知、
        # 按文书维护队列状态，B 文书成功不再关掉 A 文书的失败红框
        event["record_key"] = record_key
    await his_event_bus.publish(f"his:doctor:{doctor_id}", event)
