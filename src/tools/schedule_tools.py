from typing import Literal

from apscheduler.job import Job

from src.schedule.manager import ScheduleManager, TriggerKind
from src.tools.tool import ToolContext, ToolResult, text_result
from src.wakeup import SessionMode, WakeupInput


def describe_job(job: Job) -> str:
    """返回可用于后续管理的 ID、执行方式、指令、规则与带时区的下次时间。"""
    payload: WakeupInput = job.args[0]
    next_run = job.next_run_time.isoformat() if job.next_run_time else "已暂停"
    target = payload.creator_session_id if payload.session_mode == "current" else "每次新建会话"
    return (
        f"任务 ID：{job.id}\n指令：{payload.instruction}\n执行模式：{payload.session_mode}（{target}）" f"\n规则：{job.trigger}\n下次触发：{next_run}"
    )


# - 仅仅是限制几个参数的取值：Literal。就只是1个地方调用，这种轻量限制就行
# - 具有独立业务语义的状态、事件类型、操作类型：Enum。如果跨文件，跨模块的类型还是枚举更好，符合开闭原则，修改只用改1处
async def run_schedule_task(
    action: Literal["create", "list", "update", "pause", "resume", "cancel"],
    *,
    manager: ScheduleManager,
    context: ToolContext,
    task_id: str | None = None,
    instruction: str | None = None,
    session_mode: SessionMode | None = None,
    trigger: TriggerKind | None = None,
    run_at: str | None = None,
    interval_seconds: int | None = None,
    cron: str | None = None,
) -> ToolResult:
    """只允许管理本轮会话创建的计划，模型无法指定入口或其他会话。"""
    session_id = context.session_id
    try:
        if action not in ("create", "list", "update", "pause", "resume", "cancel"):
            raise ValueError("未知的定时任务操作。")
        if action in ("create", "list") and task_id is not None:
            raise ValueError("创建和查询列表不需要 task_id。")
        if session_mode is not None and (action != "create" or session_mode not in ("current", "new")):
            raise ValueError("仅创建时可选择 current 或 new。")
        if instruction is not None:
            if not isinstance(instruction, str) or not instruction.strip():
                raise ValueError("指令不能为空。")
            instruction = instruction.strip()
        if trigger is None and any(value is not None for value in (run_at, interval_seconds, cron)):
            raise ValueError("提供时间规则时必须指定 trigger。")
        if action not in ("create", "update") and (instruction is not None or trigger is not None):
            raise ValueError("仅创建和修改时可设置指令或时间规则。")

        if action == "list":
            jobs = manager.list_jobs(session_id)
            return text_result("\n\n".join(map(describe_job, jobs)) or "当前会话暂无定时任务。")
        if action == "create":
            if instruction is None or trigger is None:
                raise ValueError("创建定时任务必须提供 instruction 和 trigger。")
            payload = WakeupInput(
                origin=context.origin, creator_session_id=session_id, session_mode=session_mode or "current", instruction=instruction
            )
            job = manager.create(payload, trigger, run_at=run_at, interval_seconds=interval_seconds, cron=cron)
            return text_result(describe_job(job))

        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("请提供要操作的 task_id。")
        match action:
            case "update":
                if instruction is None and trigger is None:
                    raise ValueError("请提供新指令或完整时间规则。")
                job = manager.update(
                    session_id, task_id, instruction=instruction, trigger=trigger, run_at=run_at, interval_seconds=interval_seconds, cron=cron
                )
            case "pause":
                job = manager.pause(session_id, task_id)
            case "resume":
                job = manager.resume(session_id, task_id)
                if job is None:
                    return text_result("计划已过期，已从调度列表移除。", is_error=True)
            case "cancel":
                manager.cancel(session_id, task_id)
                return text_result(f"已取消定时任务 {task_id}，不影响已提交的消息。")
        return text_result(describe_job(job))
    except (ValueError, OverflowError) as error:
        return text_result(str(error), is_error=True)
