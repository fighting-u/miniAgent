import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Literal

from apscheduler.events import EVENT_JOB_EXECUTED, JobExecutionEvent
from apscheduler.job import Job
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from uuid6 import uuid7

from src.channels.base import InboundMessage, InboundType, InputSource, ReplyTarget, Submit

# 记录调度器启停和过期计划，不记录任务正文。
logger = logging.getLogger(__name__)

# 工具与调度层共用的时间规则和会话模式。
TriggerKind = Literal["date", "interval", "cron"]
SessionMode = Literal["current", "new"]


@dataclass(frozen=True)
class ScheduledInput:
    """随 Job.args 持久化，创建会话决定管理范围，入口只用于通知。"""

    origin: ReplyTarget
    creator_session_id: str
    session_mode: SessionMode
    instruction: str


async def build_scheduled_message(payload: ScheduledInput) -> InboundMessage:
    """
    每次触发生成独立请求，供调度器的成功事件监听器提交。

    每次调用都生成新的请求 ID。current 模式使用创建会话的 ID，new 模式将
    会话 ID 留空，由消息处理器在执行时创建会话。两种模式都保留原通知入口。

    Args:
        payload (ScheduledInput): 随计划保存的通知入口、创建会话 ID、执行模式和任务指令。

    Returns:
        InboundMessage: 标记为 SCHEDULED 的聊天请求，尚未提交给 Agent。
    """
    return InboundMessage(
        request_id=str(uuid7()),
        channel_id=payload.origin.channel_id,
        reply_target=payload.origin.reply_target,
        session_id=payload.creator_session_id if payload.session_mode == "current" else "",
        input=payload.instruction,
        type=InboundType.CHAT,
        source=InputSource.SCHEDULED,
    )


class ScheduleManager:
    """管理持久化计划，到期后只负责向原消息入口提交一次。"""

    def __init__(self, submit: Submit, database_url: str) -> None:
        """
        初始化异步调度器、持久化存储和消息生成成功事件的监听器。

        提交回调只保留在当前进程，不进入 JobStore。渠道就绪后由 Runtime 调用 start()。

        Args:
            submit (Submit): Runtime 提供的同步提交回调，接收一条消息并安排后续处理。
            database_url (str): SQLAlchemy 数据库连接地址，用于保存和恢复定时计划。

        Returns:
            None: 完成初始化，此时调度器尚未启动。
        """
        self.submit = submit
        self.scheduler = AsyncIOScheduler(jobstores={"default": SQLAlchemyJobStore(url=database_url)})
        self.available = False  # 异步关闭期间立即禁止工具和删除操作访问调度库。

        # 监听器，产生产生 EVENT_JOB_EXECUTED 事件后，自动调用self._on_due(event)
        self.scheduler.add_listener(self._on_due, EVENT_JOB_EXECUTED)

    def start(self) -> None:
        """
        渠道就绪后启动调度器，自动恢复调度库里的计划。

        启动成功后才允许工具管理计划，以及在删除会话前查询其名下的计划。

        Returns:
            None: 启动完成后返回。
        """
        self.scheduler.start()
        self.available = True
        logger.info("定时任务调度器已启动")

    def stop(self) -> None:
        """
        停止接收定时消息，保留数据库中的计划。

        先禁止管理操作并移除监听器，再请求调度器关闭。已提交给 Runtime 的请求
        由 Runtime 负责收尾。调度器未启动或已请求关闭时直接返回。

        Returns:
            None: 不等待已提交的 Agent 请求执行完毕。
        """
        if self.available:
            self.available = False
            self.scheduler.remove_listener(self._on_due)
            self.scheduler.shutdown(wait=False)
            logger.info("已停止接收定时任务")

    def _on_due(self, event: JobExecutionEvent) -> None:
        """
        监听 EVENT_JOB_EXECUTED 事件，将生成的定时消息提交给 Runtime。

        计划到期时，调度器先执行 build_scheduled_message()，成功后才调用本方法。
        一次性计划此时可能已从调度库移除，因此直接读取事件返回值，无需按任务 ID 回查。

        Args:
            event (JobExecutionEvent): 调度函数执行成功的事件，event.retval 是本次生成的 InboundMessage。

        Returns:
            None: 提交消息后立即返回，模型执行和渠道投递由后续流程完成。
        """
        self.submit(event.retval)

    def _require_available(self) -> None:
        """
        检查当前是否允许访问调度库。

        避免将尚未入库的计划误报为创建成功，或在停机期间因无法查询计划而误删会话。

        Returns:
            None: 调度器可用时正常返回。

        Raises:
            ValueError: 调度器尚未启动或正在关闭。
        """
        if not self.available:
            raise ValueError("定时任务调度器暂不可用，请稍后再试。")

    def _build_trigger(self, trigger: TriggerKind, run_at: str | None, interval_seconds: int | None, cron: str | None) -> BaseTrigger:
        """
        校验时间参数并构造触发器，供创建和修改计划共用。

        三个时间参数中只能提供与触发类型对应的一项，其余两项必须为 None。

        Args:
            trigger (TriggerKind): 触发类型，date 表示一次性，interval 表示固定间隔，cron 表示按日历规则触发。
            run_at (str | None): date 使用的未来时间，采用带时区的 ISO 8601 格式，例如 2027-01-04T09:00:00+08:00。
            interval_seconds (int | None): interval 使用的间隔秒数，必须为正整数。
            cron (str | None): cron 使用的五段表达式，按调度器时区解释，例如 0 9 * * mon-fri。

        Returns:
            BaseTrigger: 对应的 DateTrigger、IntervalTrigger 或 CronTrigger 实例。

        Raises:
            ValueError: 时间参数缺失、冲突、与类型不匹配，或时间值、间隔、表达式无效。
        """
        if sum(value is not None for value in (run_at, interval_seconds, cron)) != 1:
            raise ValueError("请只提供与 trigger 对应的一个时间参数。")
        if trigger == "date" and isinstance(run_at, str):
            # Python 3.10 的 fromisoformat 需要显式 UTC 偏移。
            if run_at.endswith("Z"):
                run_at = run_at[:-1] + "+00:00"
            when = datetime.fromisoformat(run_at)
            if when.tzinfo is None or when <= datetime.now(timezone.utc):
                raise ValueError("run_at 必须是带时区的 ISO 8601 未来时间。")
            return DateTrigger(run_date=when)
        if trigger == "interval" and type(interval_seconds) is int and interval_seconds > 0:
            return IntervalTrigger(seconds=interval_seconds, timezone=self.scheduler.timezone)
        if trigger == "cron" and isinstance(cron, str):
            return CronTrigger.from_crontab(cron, timezone=self.scheduler.timezone)
        raise ValueError("date 需提供 run_at，interval 需提供正整数 interval_seconds，cron 需提供五段表达式。")

    def create(
        self,
        payload: ScheduledInput,
        trigger: TriggerKind,
        *,
        run_at: str | None = None,
        interval_seconds: int | None = None,
        cron: str | None = None,
    ) -> Job:
        """
        创建并持久化定时计划。

        将 build_scheduled_message 注册为到期执行的函数，将 payload 保存为它的参数。
        任务 ID 和首次触发时间由调度器生成。

        Args:
            payload (ScheduledInput): 随计划保存的通知入口、创建会话 ID、执行模式和任务指令。
            trigger (TriggerKind): 触发类型，date 表示一次性，interval 表示固定间隔，cron 表示按日历规则触发。
            run_at (str | None): date 使用的未来时间，采用带时区的 ISO 8601 格式，例如 2027-01-04T09:00:00+08:00。
            interval_seconds (int | None): interval 使用的间隔秒数，必须为正整数。
            cron (str | None): cron 使用的五段表达式，按调度器时区解释，例如 0 9 * * mon-fri。

        Returns:
            Job: 已登记的计划，可通过 id 和 next_run_time 获取任务 ID 和下次触发时间。

        Raises:
            ValueError: 调度器不可用，或触发类型与时间参数未通过校验。
        """
        self._require_available()
        rule = self._build_trigger(trigger, run_at, interval_seconds, cron)
        # add_job() 注册计划并返回 Job。到期时，调度器解包 args，执行 await build_scheduled_message(payload)。
        # 执行成功后，监听器 _on_due() 从 event.retval 取得函数返回的 InboundMessage。
        return self.scheduler.add_job(
            build_scheduled_message,  # func：到期时调用的函数，这里只传函数本身。
            rule,  # trigger：触发器，决定何时调用 func。
            args=(payload,),  # 传给 func 的位置参数。末尾的逗号表示这是只含一个 ScheduledInput 的元组。
        )

    def list_jobs(self, creator_session_id: str) -> list[Job]:
        """
        列出指定会话创建的计划，删除会话前也复用此查询。

        按创建会话筛选，包含已暂停的计划和每次在新会话执行的计划。切换入口不影响查询结果。

        Args:
            creator_session_id (str): 要查询的创建会话 ID，删除会话时传入待删除会话的 ID。

        Returns:
            list[Job]: 该会话名下的全部现存计划，没有匹配项时返回空列表。

        Raises:
            ValueError: 调度器尚未启动或正在关闭。
        """
        self._require_available()
        return [job for job in self.scheduler.get_jobs() if job.args[0].creator_session_id == creator_session_id]

    def _get_job(self, creator_session_id: str, task_id: str) -> Job:
        """
        按任务 ID 查询计划并核对创建会话。

        修改、暂停、恢复和取消共用此检查。计划不存在与归属不符时返回相同的错误提示。

        Args:
            creator_session_id (str): 发起管理操作的会话 ID，必须与计划的创建会话一致。
            task_id (str): 创建计划时由调度器分配的任务 ID。

        Returns:
            Job: 属于当前会话的定时计划。

        Raises:
            ValueError: 调度器不可用、计划不存在或计划不属于当前会话。
        """
        self._require_available()
        job = self.scheduler.get_job(task_id)
        if job is None or job.args[0].creator_session_id != creator_session_id:
            raise ValueError("当前会话下不存在该定时任务。")
        return job

    def update(
        self,
        creator_session_id: str,
        task_id: str,
        *,
        instruction: str | None = None,
        trigger: TriggerKind | None = None,
        run_at: str | None = None,
        interval_seconds: int | None = None,
        cron: str | None = None,
    ) -> Job:
        """
        一次写回任务指令和触发规则，保留创建会话、执行模式和通知入口。

        只修改指令时保留下次触发时间。更换规则时，从当前时间重新计算下次触发时间。
        已暂停的计划仍保持暂停，直到调用 resume()。

        Args:
            creator_session_id (str): 发起管理操作的会话 ID，必须与计划的创建会话一致。
            task_id (str): 创建计划时由调度器分配的任务 ID。
            instruction (str | None): 新任务指令，传入 None 时保留原指令。
            trigger (TriggerKind | None): 新触发类型，传入 None 时沿用原规则并忽略时间参数。
            run_at (str | None): date 使用的未来时间，采用带时区的 ISO 8601 格式，例如 2027-01-04T09:00:00+08:00。
            interval_seconds (int | None): interval 使用的间隔秒数，必须为正整数。
            cron (str | None): cron 使用的五段表达式，按调度器时区解释，例如 0 9 * * mon-fri。

        Returns:
            Job: 已保存修改的计划，暂停时 next_run_time 为 None。

        Raises:
            ValueError: 调度器不可用、计划不存在或归属不符、新规则无效，或启用中的计划无法计算下次触发时间。
        """
        job = self._get_job(creator_session_id, task_id)
        payload = job.args[0]
        if instruction is not None:
            payload = replace(payload, instruction=instruction)
        rule = job.trigger
        next_run = job.next_run_time
        if trigger is not None:
            rule = self._build_trigger(trigger, run_at, interval_seconds, cron)
            if next_run is not None:
                next_run = rule.get_next_fire_time(None, datetime.now(self.scheduler.timezone))
                if next_run is None:
                    raise ValueError("新规则没有可用的下次触发时间。")
        return self.scheduler.modify_job(task_id, args=(payload,), trigger=rule, next_run_time=next_run)

    def pause(self, creator_session_id: str, task_id: str) -> Job:
        """
        暂停计划的后续触发，保留指令和时间规则，便于之后恢复。

        已经提交给 Runtime 的消息继续由消息处理器管理。

        Args:
            creator_session_id (str): 发起管理操作的会话 ID，必须与计划的创建会话一致。
            task_id (str): 创建计划时由调度器分配的任务 ID。

        Returns:
            Job: 暂停后的计划，next_run_time 为 None。

        Raises:
            ValueError: 调度器不可用、计划不存在或计划不属于当前会话。
        """
        job = self._get_job(creator_session_id, task_id)
        return self.scheduler.pause_job(job.id)

    def resume(self, creator_session_id: str, task_id: str) -> Job | None:
        """
        恢复已暂停的计划。计划已启用时直接返回，不改变下次触发时间。

        已过期的一次性计划会从调度库移除，不再补发。其他暂停计划由调度器重新计算下次触发时间。

        Args:
            creator_session_id (str): 发起管理操作的会话 ID，必须与计划的创建会话一致。
            task_id (str): 创建计划时由调度器分配的任务 ID。

        Returns:
            Job | None: 返回已启用的计划。计划已过期或没有下一次触发时间时返回 None。

        Raises:
            ValueError: 调度器不可用、计划不存在或计划不属于当前会话。
        """
        job = self._get_job(creator_session_id, task_id)
        if job.next_run_time is not None:
            return job
        if isinstance(job.trigger, DateTrigger) and job.trigger.run_date <= datetime.now(timezone.utc):
            logger.info("一次性定时任务已过期：task_id=%s", job.id)
            self.scheduler.remove_job(job.id)
            return None
        return self.scheduler.resume_job(job.id)

    def cancel(self, creator_session_id: str, task_id: str) -> None:
        """
        从调度库删除计划，取消后续触发。

        取消计划不会撤回已提交的消息，也不会中断正在执行的轮次。

        Args:
            creator_session_id (str): 发起管理操作的会话 ID，必须与计划的创建会话一致。
            task_id (str): 创建计划时由调度器分配的任务 ID。

        Returns:
            None: 计划删除成功后返回。

        Raises:
            ValueError: 调度器不可用、计划不存在或计划不属于当前会话。
        """
        job = self._get_job(creator_session_id, task_id)
        self.scheduler.remove_job(job.id)
