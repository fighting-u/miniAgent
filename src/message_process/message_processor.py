import asyncio
import logging
from pathlib import Path

from openai import AsyncOpenAI

from src.channels.base import (
    InboundMessage, InboundType, InputSource, ReplyTarget, OutboundEvent, OutboundType, QueueReturnedEvent, SessionEvent, SessionListEvent, TextEvent,
)
from src.compact.compactor import ContextCompactor
from src.config import Config, MessageAppendMode
from src.hook.hook import HookManager
from src.message_process.attachment_buffer import AttachmentBuffer
from src.message_process.turn_runner import TurnRunner
from src.session.session import Session, TurnContext, TurnInterrupted, TurnType
from src.session.session_manager import SessionManager
from src.tools.tool_manager import ToolManager

# 记录请求处理和会话选择情况。
logger = logging.getLogger(__name__)

# 发出中断信号后，给原请求收集工具结果的宽限时间（秒）。
STOP_GRACE_SECONDS = 0.1


class MessageProcessor:
    """处理通道提交的消息，并将聊天轮次交给 TurnRunner。"""

    def __init__(
        self,
        config: Config,
        client: AsyncOpenAI,
        tool_manager: ToolManager,
        session_manager: SessionManager,
        compactor: ContextCompactor,
        hook_manager: HookManager,
        requests: dict[asyncio.Task, InboundMessage],
        background_tasks: list[asyncio.Task],
    ) -> None:
        """保存共享依赖，并创建并发信号量和轮次执行器。"""
        self.config = config
        self.tool_manager = tool_manager  # 提供估算上下文窗口用量所需的工具定义。
        self.session_manager = session_manager
        self.compactor = compactor  # 全局共享上下文压缩器，供手动 /compact 和自动检测共用。
        self.hook_manager = hook_manager  # 触发用户输入前的 Hook。
        self.max_concurrent_requests = asyncio.Semaphore(config.max_concurrent_requests)  # 请求并发上限。
        self.requests = requests
        self.closing: bool = False  # 关闭期间阻止已提交但尚未开始的请求启动新轮次。
        self.attachment_buffer: AttachmentBuffer = AttachmentBuffer()  # 各入口等待正文的附件，首次聊天前也可以暂存。

        # todo: 后面应限制，/resume no必须紧跟着/resume出现
        # 各入口最近展示的编号顺序，不随会话更新时间改变。
        self.session_choices: dict[ReplyTarget, list[str]] = {}  
        self.turn_runner = TurnRunner(
            client=client,
            config=config,
            tool_manager=tool_manager,
            session_manager=session_manager,
            compactor=compactor,
            hook_manager=hook_manager,
            background_tasks=background_tasks,
        )

    def _discard_attachments(self, origin: ReplyTarget, request_id: str) -> None:
        """会话切换或删除成功后，清除对应入口还没提交的附件。

        Args:
            origin (ReplyTarget): 受本次会话变更影响的入口。
            request_id (str): 触发变更的命令请求 ID。
        """
        pending = self.attachment_buffer.take(origin)
        if pending:
            logger.info("会话变更，清除暂存附件：request=%s channel=%s count=%s",
                        request_id, origin.channel_id, len(pending))

    async def _select_session(self, inbound_message: InboundMessage, session_id: str, title: str) -> None:
        """已有 ID 严格恢复。新窗口仅为终端预分配标识，首次聊天才创建 Session。"""
        # /new 即使前后都没有会话 ID，也表示放弃当前入口尚未发送的附件。
        switching = not session_id or session_id != inbound_message.session_id
        if session_id:
            session = self.session_manager.get(session_id)
            if session is None:
                raise ValueError("会话不存在或已删除。")
            items = await self.session_manager.history(session_id)
            self.session_manager.bind(inbound_message.origin, session_id if session.persisted else "")
        else:
            if inbound_message.channel_id in self.session_manager.terminal_ids:
                session_id = self.session_manager.new_session_id()
            items = []
            # 尚未实际聊天的新标识不绑定到磁盘会话，重启后仍为空白。
            self.session_manager.bind(inbound_message.origin, "")

        if switching:
            self._discard_attachments(inbound_message.origin, inbound_message.request_id)
        inbound_message.session_id = session_id
        await self.session_manager.message_dispatcher.send(
            inbound_message, SessionEvent(type=OutboundType.SESSION, title=title, items=items, model=self.config.model, workdir=str(Path.cwd().resolve()))
        )
        logger.info("入口已选择会话：channel=%s session=%s", inbound_message.channel_id, session_id)

    async def _history(self, inbound_message: InboundMessage) -> None:
        """返回只读历史；客户端启动未指定会话时查询该入口保存的选择。"""
        if not inbound_message.session_id:
            inbound_message.session_id = self.session_manager.terminal_defaults.get(inbound_message.channel_id, "")
        items = await self.session_manager.history(inbound_message.session_id)
        sent = await self.session_manager.message_dispatcher.send(
            inbound_message,
            SessionEvent(
                type=OutboundType.SESSION_HISTORY,
                title="会话历史" if inbound_message.session_id else "新会话",
                items=items,
                model=self.config.model,
                workdir=str(Path.cwd().resolve()),
            ),
        )

        if sent:
            self.session_manager.bind(inbound_message.origin, inbound_message.session_id, persist=False)

    async def _list_sessions(self, inbound_message: InboundMessage) -> None:
        """发送会话列表，不创建会话或改变入口选择。"""
        entries = self.session_manager.list_sessions()
        if await self.session_manager.message_dispatcher.send(inbound_message, SessionListEvent(sessions=entries)):
            self.session_choices[inbound_message.origin] = [entry.id for entry in entries]

    async def _acquire_session(self, inbound_message: InboundMessage, session: Session, requester_id: ReplyTarget | None) -> bool:
        """尝试取得会话占用；冲突时按同来源忙碌或其他来源占用发送中文提示。"""
        if self.session_manager.try_acquire_session_lock(session, requester_id):
            return True
        if session.owner == requester_id:
            logger.warning("会话正在处理请求：session_id=%s requester_id=%s", session.id, requester_id)
            await self._send_notice(inbound_message, TextEvent(type=OutboundType.ERROR, text="当前会话正在处理请求，请稍后再试。"))
        else:
            logger.warning("会话占用冲突：session_id=%s 请求人=%s 会话当前的owner=%s", session.id, requester_id, session.owner)
            await self._send_notice(
                inbound_message, TextEvent(type=OutboundType.ERROR, text="该会话已被其他入口占用，请稍后再试。")
            )
        return False

    async def _send_notice(self, request: InboundMessage, event: TextEvent) -> None:
        """
        拒收、执行错误和队列清理提示直接通知提交入口。
        主动任务额外标明来源和执行会话。
        """
        if request.source == InputSource.AUTOMATIC:
            event.session_id = request.session_id
            prefix = f"[主动任务 · 会话 {request.session_id}]" if request.session_id else "[主动任务]"
            event.text = f"{prefix} {event.text}"
            await self.session_manager.message_dispatcher.push(request.origin, event)
        else:
            await self.session_manager.message_dispatcher.send(request, event)

    async def _send_done(self, request: InboundMessage) -> None:
        """结束指定请求，让渠道释放它的回复信息。"""
        if request.source == InputSource.USER:
            await self.session_manager.message_dispatcher.send(request, OutboundEvent(type=OutboundType.DONE))

    async def _send_queue_status(self, request: InboundMessage, session: Session, notice: str = "") -> None:
        """按最新位置编号展示等待列表，编号仅对当前队列有效。"""
        if request.source == InputSource.AUTOMATIC:
            notice = f"[主动任务] 已触发，排在第 {len(session.queued_inputs)} 位。"
        lines = [notice] if notice else []
        if session.queued_inputs:
            lines.append("消息排队等候中：")
            lines.extend(f"{i}. {item.queue_text}" for i, item in enumerate(session.queued_inputs, 1))
            lines.extend(["发送 /cancel <编号> 取消排队消息", "发送 /steer <编号> 插入当前轮次"])
        else:
            lines.append("当前没有排队消息。")
        await self.session_manager.send_turn_event(
            session, request, TextEvent(type=OutboundType.STATUS, text="\n".join(lines))
        )

    async def _finish_waiting(self, requests: list[InboundMessage], reason: str | None) -> None:
        """逐条结束已经移出的请求，统一退回后不重复提示。"""
        for request in requests:
            if reason:
                await self._send_notice(request, TextEvent(type=OutboundType.STATUS, text=reason))
            await self._send_done(request)

    async def _cancel(self, command: InboundMessage, session: Session, number: int) -> None:
        """取消指定位置的消息，结束原请求并显示新的顺序。"""
        request = session.queued_inputs[number - 1]
        del session.queued_inputs[number - 1]
        logger.info("已取消排队消息：session=%s request=%s", session.id, request.request_id)
        await self._send_done(request)
        await self._send_queue_status(command, session, f"已取消第 {number} 条排队消息。")

    @staticmethod
    def _steer_block_reason(turn: TurnContext) -> str | None:
        """自动追加和手动提升使用同一组限制。"""
        if turn.stop_finished is not None:
            return "当前任务正在中断，请稍后重试。"
        if turn.turn_type == TurnType.COMPACT:
            return "正在手动压缩，无法插入消息，请在压缩结束后重试。"
        if turn.task.done():
            return "当前轮次已结束，无法插入消息，请稍后重试。"
        return None

    async def _steer(self, request: InboundMessage, session: Session, number: int | None = None) -> None:
        """接受同轮输入或提升排队消息，只取消当前主模型请求。"""
        turn = session.active_turn
        message = request
        if number is not None:
            message = session.queued_inputs[number - 1]
            del session.queued_inputs[number - 1]
        turn.accept_input(message)
        if turn.llm_request_task is not None:
            turn.llm_request_task.cancel()
        logger.info("已接受同轮追加：session=%s request=%s", session.id, message.request_id)
        if number is not None:
            await self._send_done(message)
            await self._send_queue_status(request, session, f"已将第 {number} 条排队消息插入当前轮次。")
            return
        prefix = "[主动任务] 已触发，" if message.source == InputSource.AUTOMATIC else ""
        await self.session_manager.send_turn_event(
            session, request, TextEvent(type=OutboundType.STATUS, text=prefix + "已追加到当前轮次。")
        )

    @staticmethod
    def _require_owner(session: Session, request: InboundMessage) -> None:
        """命令不能接管后台任务，也不能控制其他入口正在处理的会话。"""
        if session.owner is None:
            raise ValueError("会话正在后台执行，请先发送普通消息接管交互。")
        if session.owner != request.origin:
            raise ValueError("该会话已被其他入口占用，请稍后再试。")

    async def _stop(self, inbound_message: InboundMessage, argument: str) -> None:
        """按当前会话和来源处理停止命令，无需申请聊天并发名额。"""
        if argument:
            raise ValueError("/stop 暂不接受额外参数。")
        session = self.session_manager.sessions.get(inbound_message.session_id)
        if session is None or session.active_turn is None:
            status = "当前没有正在执行的任务"
        else:
            self._require_owner(session, inbound_message)
            status = await self.interrupt_turn(session, inbound_message)
        if status:
            await self.session_manager.message_dispatcher.send(
                inbound_message, TextEvent(type=OutboundType.STATUS, text=status)
            )

    async def interrupt_turn(self, session: Session, request: InboundMessage | None = None) -> str | None:
        """停止本轮并退回中断前的队列，原消费协程负责续跑和释放占用。"""
        turn_context = session.active_turn
        if turn_context is None:
            return "当前没有正在执行的任务"
        # 已经在中断了，针对重复发送/stop的情况
        if turn_context.stop_finished is not None:
            return "正在中断"

        # 首次让出控制权前划分新旧队列。业务已结束时只退回等待项。
        task = turn_context.task
        running = not task.done()
        # 设置中断标记
        turn_context.stop_finished = asyncio.get_running_loop().create_future()

        waiting_inputs = list(session.queued_inputs)
        session.queued_inputs.clear()
        logger.info("请求中断：session=%s waiting_inputs=%s", session.id, len(waiting_inputs))
        
        success = False
        try:
            if running:
                _, pending = await asyncio.wait({task}, timeout=STOP_GRACE_SECONDS)
                if pending:
                    logger.info("中断宽限期结束，取消本轮任务：session=%s", session.id)
                    task.cancel()
                    await asyncio.wait({task})

            # 可能原请求发生异常，比如磁盘写入失败，那么中断也不能进行了，前面就已经出问题了
            if not task.cancelled():
                error = task.exception()
                if error is not None and not isinstance(error, TurnInterrupted):
                    raise error
                
            if running:
                self.session_manager.record_interrupted_turn(session)
                logger.info("中断补记完成：session=%s", session.id)
            success = True
        except Exception:
            logger.exception("中断收尾失败：session=%s", session.id)
            self.session_manager.reload(session)
            raise
        finally:
            try:
                if waiting_inputs and success and request is not None:
                    await self.session_manager.message_dispatcher.send(
                        request, QueueReturnedEvent(messages=[item.queue_text for item in waiting_inputs])
                    )
                    await self._finish_waiting(waiting_inputs, None)
                elif waiting_inputs:
                    # 几乎不可达的异常情况
                    reason = "服务正在关闭" if self.closing else "中断收尾失败"
                    await self._finish_waiting(waiting_inputs, f"{reason}，排队消息已取消，请重新发送。")
            finally:
                # 设置中断成功或失败
                turn_context.stop_finished.set_result(success)
        
        if request is not None and not waiting_inputs:
            return "已中断当前任务。"

    async def _notify_answer(self, target: ReplyTarget, session_id: str, answer: str) -> None:
        """额外通知只包含最终正文，不切换收件入口的会话。"""
        await self.session_manager.message_dispatcher.push(
            target, TextEvent(type=OutboundType.STATUS, session_id=session_id, text=f"[主动任务 · 会话 {session_id}] {answer}")
        )

    async def _finish_turn(self, session: Session, request: InboundMessage, tokens_before: int) -> bool:
        """等待聊天或压缩退出，完成原请求回执，返回能否继续消费队列。"""
        turn_context = session.active_turn
        await asyncio.wait({turn_context.task})

        # 业务完成后到达的 /stop 只退回旧队列，不撤销已完成的回答。
        if turn_context.notify_targets and not turn_context.task.cancelled() and turn_context.task.exception() is None:
            answer = turn_context.task.result()
            if answer:
                for target in turn_context.notify_targets:
                    await self._notify_answer(target, session.id, answer)

        # 如果没发生中断， 正常处理压缩 或者 普通请求的统计token消耗
        if turn_context.stop_finished is None:
            # 正常路径在这里抛出业务异常，中断路径由 interrupt_turn 检查。
            turn_context.task.result()
            usage = self.compactor.format_usage_summary(session, tokens_before, tools=self.tool_manager.get_schemas())
            
            if turn_context.turn_type == TurnType.COMPACT:
                event = TextEvent(type=OutboundType.STATUS, text=f"上下文已压缩。\n\n{usage}")
            else:
                event = TextEvent(type=OutboundType.USAGE_SUMMARY, text=usage)
            await self.session_manager.send_turn_event(session, request, event)

        success = True
        # 如有发生中断，等历史补记和旧队列退回后，再结束原请求。
        if turn_context.stop_finished is not None:
            success = await turn_context.stop_finished
            if not success:
                await self._send_notice(
                    request, TextEvent(type=OutboundType.ERROR, text="本轮中断收尾失败，已停止处理队列。")
                )

        await self._send_done(request)

        # DONE 发送期间也可能收到 /stop。此时只等待旧队列退回，不补记已完成的轮次。
        if turn_context.stop_finished is not None and not turn_context.stop_finished.done():
            success = await turn_context.stop_finished
        session.active_turn = None
        return success

    async def _compact(self, inbound_message: InboundMessage, argument: str) -> bool:
        """手动压缩当前会话的完整有效历史，成功接手后自行结束回执并继续消费队列。"""
        if argument:
            raise ValueError("/compact 暂不接受额外参数。")
        
        session = self.session_manager.get(inbound_message.session_id) if inbound_message.session_id else None
        if session is not None and session.active_turn is not None:
            reject_reason = "当前会话正在执行任务，请结束后再压缩。"
        elif session is None or not session.persisted or not session.messages:
            reject_reason = "当前会话还没有可压缩的历史。"
        elif self.max_concurrent_requests.locked():
            logger.warning("手动压缩时请求并发已达上限：session=%s", session.id)
            reject_reason = "当前请求太多，请稍后再试。"
        else:
            reject_reason = ""
        
        if reject_reason:
            await self.session_manager.message_dispatcher.send(inbound_message, TextEvent(type=OutboundType.STATUS, text=reject_reason))
            return False

        requester_id = inbound_message.origin
        async with self.max_concurrent_requests:
            if not await self._acquire_session(inbound_message, session, requester_id):
                return False
            try:
                self.session_manager.recover_pending_tools(session)
                tokens_before_compact = session.token_usage.total_reported_tokens

                turn = TurnContext(turn_type=TurnType.COMPACT)
                session.active_turn = turn
                turn.task = asyncio.create_task(self.compactor.compact(session, phase="manual"))
                
                await self.session_manager.message_dispatcher.send(
                    inbound_message, TextEvent(type=OutboundType.STATUS, text="正在压缩上下文...")
                )
                if await self._finish_turn(session, inbound_message, tokens_before_compact):
                    await self._run_queued(session)
            except Exception:
                self.session_manager.reload(session)
                raise
            finally:
                await self._release_session(session)
        return True

    async def _new(self, inbound_message: InboundMessage, argument: str) -> None:
        """切换到新会话，首次聊天时再创建会话文件。"""
        if argument:
            raise ValueError("/new 是开启新对话命令，不接受额外参数。")
        await self._select_session(inbound_message, "", "新会话")

    async def _queue_command(self, inbound_message: InboundMessage, command: str, argument: str) -> None:
        """校验队列编号和来源，再取消或提升指定消息。"""
        if not argument.isdecimal() or int(argument) < 1:
            raise ValueError(f"请使用 {command} <排队编号>，编号从 1 开始。")
        number = int(argument)
        session = self.session_manager.sessions.get(inbound_message.session_id)
        if session is None or session.active_turn is None:
            raise ValueError("当前没有排队消息。")
        self._require_owner(session, inbound_message)
        if number > len(session.queued_inputs):
            await self._send_queue_status(inbound_message, session, "排队编号超出范围。")
        elif command == "/cancel":
            await self._cancel(inbound_message, session, number)
        else:
            reason = self._steer_block_reason(session.active_turn)
            if reason:
                await self._send_queue_status(inbound_message, session, reason)
                return
            await self._steer(inbound_message, session, number)

    async def _resume(self, inbound_message: InboundMessage, argument: str) -> None:
        """无参数时列出会话，否则按上次展示的编号恢复会话。"""
        if not argument:
            await self._list_sessions(inbound_message)
            return
        number = int(argument)
        choices = self.session_choices.get(inbound_message.origin, [])
        if not choices:
            raise ValueError("请先发送 /resume 查看历史会话列表。")
        if not 1 <= number <= len(choices):
            raise ValueError(f"会话编号超出范围，请输入 1 到 {len(choices)} 之间的编号。")
        await self._select_session(inbound_message, choices[number - 1], "已恢复会话")

    async def _delete(self, inbound_message: InboundMessage, argument: str) -> None:
        """无参数时列出会话，收到客户端确认后删除指定会话。"""
        if not argument:
            await self._list_sessions(inbound_message)
            return
        session_id, _, confirmation = argument.partition(" ")
        # todo: 太粗糙了
        if confirmation != "confirm":
            raise ValueError("删除前需要客户端二次确认。")
        if any(task is not asyncio.current_task() and request.session_id == session_id for task, request in self.requests.items()):
            raise ValueError("该会话仍有等待或执行中的请求，请稍后删除。")
        if self.tool_manager.schedule_manager.list_jobs(session_id):
            raise ValueError("该会话仍有定时任务，请先在该会话中取消所有定时任务，再删除会话。")
        if self.tool_manager.event_manager.list_subscriptions(session_id):
            raise ValueError("该会话仍有事件订阅，请先在该会话中取消所有事件订阅，再删除会话。")

        # 同一会话可能被多个入口选中，删除时一并清除这些入口的暂存。
        removed = self.session_manager.delete(session_id)
        for origin in removed:
            self._discard_attachments(origin, inbound_message.request_id)

        if session_id == inbound_message.session_id:
            await self._select_session(inbound_message, "", "当前会话已删除，已开启新会话")
        await self.session_manager.message_dispatcher.send(
            inbound_message, TextEvent(type=OutboundType.STATUS, text="已删除所选会话。")
        )

    async def _try_command(self, inbound_message: InboundMessage) -> bool:
        """识别并分发命令，未匹配时交给普通聊天处理。"""
        parts = inbound_message.input.split(maxsplit=1)
        command = parts[0]
        argument = parts[1] if len(parts) > 1 else ""
        match command:
            case "/stop":
                await self._stop(inbound_message, argument)
            case "/new":
                await self._new(inbound_message, argument)
            case "/compact":
                if await self._compact(inbound_message, argument):
                    return True  # 已由压缩轮次发送 DONE。
            case "/cancel" | "/steer":
                await self._queue_command(inbound_message, command, argument)
            case "/resume":
                await self._resume(inbound_message, argument)
            case "/delete":
                await self._delete(inbound_message, argument)
            case _:
                return False
        await self._send_done(inbound_message)
        return True

    async def _run_queued(self, session: Session) -> None:
        """在同一会话占用和并发名额内，依次执行原请求并分别结束回执。"""

        # closing表示程序是否被ctrl+c中断关闭
        while session.queued_inputs and not self.closing:
            inbound_message = session.queued_inputs.popleft()
            created = (
                inbound_message.source == InputSource.USER
                and inbound_message.channel_id in self.session_manager.terminal_ids
                and not inbound_message.session_id
            )
            inbound_message.session_id = session.id
            turn = TurnContext(turn_type=TurnType.NORMAL)
            try:
                # recover_pending_tools是针对异常程序退出，非正常中断的处理，如进程强制结束，结果工具结果还没写入
                self.session_manager.recover_pending_tools(session)
                self.hook_manager.trigger("PreUserPromptSubmit", Path.cwd().resolve())

                tokens_before_turn = session.token_usage.total_reported_tokens
                session.turn_id += 1
                turn.accept_input(inbound_message)
                session.active_turn = turn
                turn.task = asyncio.create_task(self.turn_runner.run_turn(inbound_message))

                # 首次创建时通知终端保存实际会话 ID。
                if created:
                    await self.session_manager.message_dispatcher.send(inbound_message, OutboundEvent(type=OutboundType.SESSION_CREATED))
                if not await self._finish_turn(session, inbound_message, tokens_before_turn):
                    return
            except Exception as error:
                # todo: 正常请求超出上下文时，该ui提示
                logger.exception("聊天轮次执行失败：session=%s request=%s", session.id, inbound_message.request_id)
                await self._send_notice(inbound_message, TextEvent(type=OutboundType.ERROR, text=str(error)))
                
                # 仅在真实执行错误时重建历史，普通中断由中断方补记。
                try:
                    self.session_manager.reload(session)
                except Exception:
                    logger.exception("轮次失败后恢复历史失败：session=%s", session.id)
                    await self._send_notice(
                        inbound_message, TextEvent(type=OutboundType.ERROR, text="会话历史恢复失败，请检查会话文件。")
                    )

                await self._send_done(inbound_message)
                return

    def _accept_user_input(self, message: InboundMessage, session: Session) -> None:
        """用户聊天通过接收检查后，确定交互入口并合并此前暂存的附件。

        Args:
            message (InboundMessage): 即将入队或追加的用户正文，可能自带附件。
            session (Session): 已取得占用的空闲会话，或允许本次输入的忙碌会话。
        """
        origin = message.origin
        if session.active_turn is None:
            self.session_manager.bind(origin, session.id)
        elif session.owner is None:
            session.owner = origin

        # 绑定失败时保留暂存。登记输入后整批附件只跟随本条正文，出队时不再合并。
        pending = self.attachment_buffer.take(origin)
        if pending:
            message.attachments = pending + message.attachments
            logger.info("正文合并暂存附件：request=%s pending=%s total=%s",
                        message.request_id, len(pending), len(message.attachments))

    async def _accept_busy_input(self, message: InboundMessage, session: Session) -> bool:
        """忙碌会话沿用已有消费者。只有成功登记的普通输入可以接管后台交互。

        Args:
            message (InboundMessage): 新到的消息，文字和附件始终一起追加或排队。
            session (Session): 正在执行任务的目标会话。

        Returns:
            bool: 入队成功时由队列负责结束请求，其他情况由入口发送 DONE。
        """
        automatic = message.source == InputSource.AUTOMATIC
        turn = session.active_turn
        if not automatic:
            # 检验会话是否已被占用
            if session.owner is not None and session.owner != message.origin:
                logger.warning("拒绝跨来源追加：session=%s requester=%s", session.id, message.origin)
                raise ValueError("该会话已被其他入口占用，请稍后再试。")
            if session.owner is None and not self.session_manager.can_interact(message.origin, session.id):
                raise ValueError("请先恢复该会话再接管交互。")

            # 目前设计是等待审批期间仍然允许追加消息，只有 yes 和 no 被视为审批答复。
            approval = session.pending_approval
            if approval is not None and not message.attachments and message.input in {"yes", "no"}:
                if (session.owner == message.origin and self.session_manager.can_interact(message.origin, session.id)
                        and turn.stop_finished is None and not approval.done()):
                    approval.set_result(message.input == "yes")
                    logger.info("工具审批答复：session=%s answer=%s", session.id, message.input)
                return False  # 已进入中断处理时，忽略迟到的审批答复。

        steer = self.config.message_append_mode == MessageAppendMode.STEER
        if steer:
            reason = self._steer_block_reason(turn)
            if reason and not automatic:
                await self._send_notice(message, TextEvent(type=OutboundType.STATUS, text=reason))
                return False
            steer = reason is None  # 主动任务在压缩、中断或收尾期间退回排队。
        if not steer and len(session.queued_inputs) >= self.config.queue_size:
            notice = "队列已满，本条消息未入队。"
            if automatic:
                await self._send_notice(message, TextEvent(type=OutboundType.STATUS, text=notice))
            else:
                await self._send_queue_status(message, session, notice)
            return False

        # 接管到实际登记输入之间不让出控制权。
        if not automatic:
            self._accept_user_input(message, session)

        if steer:
            await self._steer(message, session)
            return False
        session.queued_inputs.append(message)
        logger.info("消息排队：session=%s waiting_inputs=%s", session.id, len(session.queued_inputs))
        await self._send_queue_status(message, session)
        return True

    async def _chat(self, inbound_message: InboundMessage) -> bool:
        """处理审批、同轮追加和排队。返回 True 表示原请求的 DONE 已交由队列负责。"""
        automatic = inbound_message.source == InputSource.AUTOMATIC
        session = self.session_manager.sessions.get(inbound_message.session_id)
        # 回复审批 和 追加消息，不占用并发名额，所以先单独判断
        if session is not None and session.active_turn is not None:
            return await self._accept_busy_input(inbound_message, session)

        # 满载时直接拒绝普通新请求，检查与获取并发名额之间不能插入 await(否则会出现9个已满，突然来10个全进入了)
        if not automatic and self.max_concurrent_requests.locked():
            logger.warning("请求并发已达上限：request=%s session=%s", inbound_message.request_id, inbound_message.session_id)
            await self.session_manager.message_dispatcher.send(
                inbound_message, TextEvent(type=OutboundType.STATUS, text="当前请求太多，请稍后再试。")
            )
            return False
        # 获取信号量，限制会话并发数
        async with self.max_concurrent_requests:
            if self.closing:
                await self._send_notice(inbound_message, TextEvent(type=OutboundType.STATUS, text="服务正在关闭。"))
                return False
            # 接受时固定目标会话，后续其他入口切换会话不改变本次请求归属。
            if automatic and inbound_message.session_id:
                session = self.session_manager.get(inbound_message.session_id)
                if session is None:
                    raise ValueError("主动任务的目标会话已删除。")
            else:
                # 按内存、磁盘、新建的顺序取得会话，/new 的标识到这里才创建对象。
                session = self.session_manager.get_or_create(inbound_message.session_id)
            if session.active_turn is not None:
                return await self._accept_busy_input(inbound_message, session)
            target = inbound_message.origin
            if automatic:
                target = self.session_manager.automatic_target(session, target)
            if not await self._acquire_session(inbound_message, session, target):
                return False
            try:
                if not automatic:
                    self._accept_user_input(inbound_message, session)
                # 原先计划在这里用 while 处理 queue，统一交给消费循环，手动压缩后也能复用。
                session.queued_inputs.append(inbound_message)
                await self._run_queued(session)
            finally:
                # 捕获执行了except也会执行finally，所以会先执行finally再执行except中的return
                await self._release_session(session)
        return True

    # todo:?
    async def _release_session(self, session: Session) -> None:
        """结束消费，异常或关闭时通知未执行的请求，再释放会话。"""
        try:
            turn = session.active_turn
            if turn is not None and turn.task is not None and not turn.task.done():
                # 外层协程异常退出时收回仍在执行的子任务，避免释放会话后继续写历史。
                turn.task.cancel()
                await asyncio.gather(turn.task, return_exceptions=True)
            session.active_turn = None
            if session.queued_inputs:
                waiting_inputs = list(session.queued_inputs)
                session.queued_inputs.clear()
                reason = "服务正在关闭" if self.closing else "前一轮执行失败"
                await self._finish_waiting(waiting_inputs, f"{reason}，排队消息已取消，请重新发送。")
        finally:
            self.session_manager.release_session_lock(session)

    async def process_message(self, inbound_message: InboundMessage) -> bool:
        """暂存纯附件，含正文的消息先分发命令，再处理聊天与审批。

        命令和入队请求自行结束，其余请求在此发送 DONE。

        Args:
            inbound_message (InboundMessage): 渠道提交的完整输入，允许只有附件。

        Returns:
            bool: 消息已处理返回 True，服务关闭或处理发生异常时返回 False。
        """
        # 已由命令或队列接手回执时，入口不再重复发送
        #  todo: 比较奇怪，后面再优化
        done_managed = False 
        try:
            if self.closing:
                logger.info("服务关闭中，拒绝请求：request=%s", inbound_message.request_id)
                await self._send_notice(
                    inbound_message, TextEvent(type=OutboundType.STATUS, text="服务正在关闭，请稍后再试。")
                )
                return False

            inbound_message.input = inbound_message.input.strip()
            match inbound_message.type:
                case InboundType.GET_HISTORY:
                    await self._history(inbound_message)
                case InboundType.LIST_SESSIONS:
                    await self._list_sessions(inbound_message)
                case InboundType.CHAT if inbound_message.input or inbound_message.attachments:
                    if inbound_message.source == InputSource.USER:
                        # 纯附件不创建会话，直接由 finally 发送 DONE，释放本条消息的回复凭据。
                        if not inbound_message.input:
                            count = self.attachment_buffer.stage(inbound_message.origin, inbound_message.attachments)
                            logger.info("暂存附件，等待正文：request=%s total=%s", inbound_message.request_id, count)
                            return True

                        # 命令和普通聊天共用入口选择，主动任务 new 的空 ID 不参与绑定查询。
                        if inbound_message.channel_id not in self.session_manager.terminal_ids:
                            inbound_message.session_id = self.session_manager.bindings.get(inbound_message.origin, "")

                        # 附件说明属于聊天正文，即便内容恰好为 /delete 也不执行命令。
                        if inbound_message.attachments:
                            # 创建会话前检查累计上限，暂存只在正文获准入队或追加时取走。
                            self.attachment_buffer.check_addition(inbound_message.origin, inbound_message.attachments)
                        else:
                            done_managed = await self._try_command(inbound_message)

                    if not done_managed:
                        done_managed = await self._chat(inbound_message)
            return True
        except Exception as error:
            logger.exception("请求处理失败：request=%s session=%s", inbound_message.request_id, inbound_message.session_id)
            await self._send_notice(inbound_message, TextEvent(type=OutboundType.ERROR, text=str(error)))
            return False
        finally:
            if not done_managed:
                await self._send_done(inbound_message)
