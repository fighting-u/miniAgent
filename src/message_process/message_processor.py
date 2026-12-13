import asyncio
import logging
from pathlib import Path

from openai import AsyncOpenAI

from src.channels.base import (
    InboundMessage, InboundType, OutboundEvent, OutboundType, SessionEvent, SessionListEvent, TextEvent,
)
from src.compact.compactor import ContextCompactor
from src.config import Config
from src.hook.hook import HookManager
from src.message_process.turn_runner import TurnRunner
from src.session.session import Session, get_owner_id
from src.session.session_manager import SessionManager
from src.tools.tool_manager import ToolManager

# 记录请求处理和会话选择情况。
logger = logging.getLogger(__name__)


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
        # todo: 后面应限制，/resume no必须紧跟着/resume出现
        self.session_choices: dict[str, list[str]] = {}  # 各入口最近展示的编号顺序，不随会话更新时间改变。
        self.turn_runner = TurnRunner(
            client=client,
            config=config,
            tool_manager=tool_manager,
            session_manager=session_manager,
            compactor=compactor,
            hook_manager=hook_manager,
            background_tasks=background_tasks,
        )

    async def _select_session(self, inbound_message: InboundMessage, session_id: str, title: str) -> None:
        """已有 ID 严格恢复；空 ID 只分配标识，首次聊天才创建 Session。"""
        if session_id:
            session = self.session_manager.get(session_id)
            items = await self.session_manager.history(session_id)
            self.session_manager.bind(inbound_message.channel_id, session_id if session.persisted else "")
        else:
            session_id = self.session_manager.new_session_id()
            items = []
            # 尚未实际聊天的新标识不绑定到磁盘会话，重启后仍为空白。
            self.session_manager.bind(inbound_message.channel_id, "")
        inbound_message.session_id = session_id
        await self.session_manager.message_dispatcher.send(
            inbound_message, SessionEvent(type=OutboundType.SESSION, title=title, items=items, model=self.config.model, workdir=str(Path.cwd().resolve()))
        )
        logger.info("入口已选择会话：channel=%s session=%s", inbound_message.channel_id, session_id)

    async def _history(self, inbound_message: InboundMessage) -> None:
        """返回只读历史；客户端启动未指定会话时查询该入口保存的选择。"""
        inbound_message.session_id = inbound_message.session_id or self.session_manager.get_binding(inbound_message.channel_id)
        items = await self.session_manager.history(inbound_message.session_id)
        await self.session_manager.message_dispatcher.send(
            inbound_message,
            SessionEvent(
                type=OutboundType.SESSION_HISTORY,
                title="会话历史" if inbound_message.session_id else "新会话",
                items=items,
                model=self.config.model,
                workdir=str(Path.cwd().resolve()),
            ),
        )

    async def _list_sessions(self, inbound_message: InboundMessage) -> None:
        """发送会话列表，不创建会话或改变入口选择。"""
        entries = self.session_manager.list_sessions()
        if await self.session_manager.message_dispatcher.send(inbound_message, SessionListEvent(sessions=entries)):
            owner_id = get_owner_id(inbound_message.channel_id, inbound_message.reply_target)
            self.session_choices[owner_id] = [entry.id for entry in entries]

    async def _acquire_session(self, inbound_message: InboundMessage, session: Session, requester_id: str) -> bool:
        """尝试取得会话占用；冲突时按同来源忙碌或其他来源占用发送中文提示。"""
        if self.session_manager.try_acquire_session_lock(session, requester_id):
            return True
        if session.owner_id == requester_id:
            logger.warning("会话正在处理请求：session_id=%s requester_id=%s", session.id, requester_id)
            await self.session_manager.message_dispatcher.send(inbound_message, TextEvent(type=OutboundType.ERROR, text="当前会话正在处理请求，请稍后再试。"))
        else:
            logger.warning("会话占用冲突：session_id=%s 请求人=%s 会话当前的owner=%s", session.id, requester_id, session.owner_id)
            await self.session_manager.message_dispatcher.send(
                inbound_message, TextEvent(type=OutboundType.ERROR, text=f"该会话已被 {session.owner_id} 占用，请稍后再试。")
            )
        return False

    async def _compact(self, inbound_message: InboundMessage, argument: str) -> None:
        """手动压缩当前会话的完整有效历史，不递增 turn_id 也不创建空会话文件。"""
        if argument:
            raise ValueError("/compact 暂不接受额外参数。")
        session = self.session_manager.get(inbound_message.session_id) if inbound_message.session_id else None
        if session is None or not session.persisted or not session.messages:
            await self.session_manager.message_dispatcher.send(
                inbound_message, TextEvent(type=OutboundType.STATUS, text="当前会话还没有可压缩的历史。")
            )
            return
        requester_id = get_owner_id(inbound_message.channel_id, inbound_message.reply_target)
        if not await self._acquire_session(inbound_message, session, requester_id):
            return
        try:
            async with self.max_concurrent_requests:
                await self.session_manager.message_dispatcher.send(
                    inbound_message, TextEvent(type=OutboundType.STATUS, text="正在压缩上下文...")
                )
                tokens_before_compact = session.token_usage.total_reported_tokens
                try:
                    self.session_manager.recover_pending_tools(session)
                    await self.compactor.compact(session, phase="manual")
                except BaseException:
                    self.session_manager.reload(session)
                    raise
                usage_text = self.compactor.format_usage_summary(
                    session, tokens_before_compact, tools=self.tool_manager.get_schemas()
                )
        finally:
            self.session_manager.release_session_lock(session)
        await self.session_manager.message_dispatcher.send(
            inbound_message, TextEvent(type=OutboundType.STATUS, text=f"上下文已压缩。\n\n{usage_text}")
        )

    async def _try_command(self, inbound_message: InboundMessage) -> bool:
        """若首词匹配已知斜杠命令则执行并返回 True，否则返回 False 交由普通对话处理。"""
        parts = inbound_message.input.split(maxsplit=1)
        command = parts[0]
        argument = parts[1] if len(parts) > 1 else ""
        if command == "/new":
            if argument:
                raise ValueError("/new 是开启新对话命令，不接受额外参数。")
            await self._select_session(inbound_message, "", "新会话")
        elif command == "/compact":
            await self._compact(inbound_message, argument)
        elif command in {"/resume", "/delete"} and not argument:
            await self._list_sessions(inbound_message)
        elif command == "/resume":
            number = int(argument)
            choices = self.session_choices.get(get_owner_id(inbound_message.channel_id, inbound_message.reply_target), [])
            if not choices:
                raise ValueError("请先发送 /resume 查看历史会话列表。")
            if not 1 <= number <= len(choices):
                raise ValueError(f"会话编号超出范围，请输入 1 到 {len(choices)} 之间的编号。")
            await self._select_session(inbound_message, choices[number - 1], "已恢复会话")
        elif command == "/delete":
            session_id, _, confirmation = argument.partition(" ")
            # todo: 太粗糙了
            if confirmation != "confirm": 
                raise ValueError("删除前需要客户端二次确认。")
            if any(task is not asyncio.current_task() and request.session_id == session_id for task, request in self.requests.items()):
                raise ValueError("该会话仍有等待或执行中的请求，请稍后删除。")
            self.session_manager.delete(session_id)
            if session_id == inbound_message.session_id:
                await self._select_session(inbound_message, "", "当前会话已删除，已开启新会话")
            await self.session_manager.message_dispatcher.send(
                inbound_message, TextEvent(type=OutboundType.STATUS, text="已删除所选会话。")
            )
        else:
            return False
        return True

    async def _chat(self, inbound_message: InboundMessage) -> None:
        """处理审批答复或执行聊天轮次，轮次结束后发送用量摘要。"""
        # 用户审批处理
        requester_id = get_owner_id(inbound_message.channel_id, inbound_message.reply_target)
        session = self.session_manager.sessions.get(inbound_message.session_id)
        if session is not None and session.owner_id == requester_id and session.pending_approval is not None:
            approval = session.pending_approval
            if inbound_message.input in {"yes", "no"} and not approval.done():
                approval.set_result(inbound_message.input == "yes")
                logger.info("工具审批答复：session=%s answer=%s", session.id, inbound_message.input)
            # 审批期间的输入到此为止，finally 仍会发送 done 以清理通道回复记录。
            return

        # 满载时直接拒绝新请求，检查与获取并发名额之间不能插入 await(否则会出现9个已满，突然来10个全进入了)
        if self.max_concurrent_requests.locked():
            logger.warning("请求并发已达上限：request=%s session=%s", inbound_message.request_id, inbound_message.session_id)
            await self.session_manager.message_dispatcher.send(
                inbound_message, TextEvent(type=OutboundType.STATUS, text="当前请求太多，请稍后再试。")
            )
            return
        async with self.max_concurrent_requests:
            # 接受时固定目标会话，后续其他入口切换会话不改变本次请求归属。
            # 按内存、磁盘、新建的顺序取得会话，/new 的标识到这里才创建对象。
            if session is None:
                session = self.session_manager.get_or_create(inbound_message.session_id)
            if not await self._acquire_session(inbound_message, session, requester_id):
                # 获取会话锁失败
                return
            try:
                if not inbound_message.session_id:
                    inbound_message.session_id = session.id
                    # 首次创建只回传 ID，入口保存标识，不刷新界面或回显用户消息。
                    await self.session_manager.message_dispatcher.send(inbound_message, OutboundEvent(type=OutboundType.SESSION_CREATED))
                self.session_manager.bind(inbound_message.channel_id, session.id)
                self.hook_manager.trigger("PreUserPromptSubmit", Path.cwd().resolve())
                tokens_before_turn = session.token_usage.total_reported_tokens
                await self.turn_runner.run_turn(inbound_message)
                usage_text = self.compactor.format_usage_summary(
                    session, tokens_before_turn, tools=self.tool_manager.get_schemas()
                )
            finally:
                self.session_manager.release_session_lock(session)
        await self.session_manager.message_dispatcher.send(inbound_message, TextEvent(type=OutboundType.USAGE_SUMMARY, text=usage_text))

    async def process_message(self, inbound_message: InboundMessage) -> None:
        """按输入类型分发；用户输入优先匹配已知斜杠命令，其余交由聊天与审批流程处理。"""
        try:
            inbound_message.input = inbound_message.input.strip()
            # todo ：加会话路由绑定方法，非cli需要进行；就看binding; 不然后面无法区分session_id为空是新对话窗口，还是只是qq未填充
            match inbound_message.type:
                case InboundType.GET_HISTORY:
                    await self._history(inbound_message)
                case InboundType.LIST_SESSIONS:
                    await self._list_sessions(inbound_message)
                case InboundType.CHAT if inbound_message.input:
                    if not await self._try_command(inbound_message):
                        await self._chat(inbound_message)
        except Exception as error:
            logger.exception("请求处理失败：request=%s session=%s", inbound_message.request_id, inbound_message.session_id)
            await self.session_manager.message_dispatcher.send(inbound_message, TextEvent(type=OutboundType.ERROR, text=str(error)))
        finally:
            await self.session_manager.message_dispatcher.send(
                inbound_message, OutboundEvent(type=OutboundType.DONE)
            )
