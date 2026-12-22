import asyncio
import logging
from copy import deepcopy
from functools import partial
from pathlib import Path

from openai import AsyncOpenAI

from src.prompt.developer import SYSTEM_PROMPT
from src.channels.base import InboundMessage, InputSource
from src.common.common import log_llm_usage
from src.compact.compactor import ContextCompactor
from src.config import Config
from src.hook.hook import HookManager
from src.memory.memory import extract_memories, load_memories, memory_messages
from src.session.session import Session, check_stop
from src.session.session_manager import SessionManager
from src.tools.local_tools import Plan
from src.tools.tool import ToolContext
from src.tools.tool_manager import ToolManager

# 记录模型请求、上下文压缩和工具执行情况。
logger = logging.getLogger(__name__)


class TurnRunner:
    """执行一轮用户请求，协调轮前/轮内自动压缩、模型调用和工具执行。"""

    def __init__(
        self,
        client: AsyncOpenAI,
        config: Config,
        tool_manager: ToolManager,
        session_manager: SessionManager,
        compactor: ContextCompactor,
        hook_manager: HookManager,
        background_tasks: list[asyncio.Task],
    ) -> None:
        """使用共享的模型、工具、会话管理器、压缩器、Hook 管理器和后台任务列表。"""
        self.client = client
        self.config = config
        self.tool_manager = tool_manager
        self.session_manager = session_manager
        self.compactor = compactor
        self.hook_manager = hook_manager
        self.background_tasks = background_tasks

    async def _append_turn_input(self, session: Session, message: InboundMessage) -> None:
        """只根据本轮首条输入召回一次记忆，与已收到的同轮消息一起提交。

        Args:
            session (Session): 持有本轮待记录输入的会话。
            message (InboundMessage): 本轮首条消息，记忆检索只需要正文。

        Returns:
            None: 图片和文档说明统一在记录输入时构造一次。
        """
        # 进入工具循环前只召回一次，当前问题参与检索，召回结果和问题一起提交。
        # 开启配置才进行长期记忆检索
        relevant_memories = ""
        if self.config.long_term_memory_enabled and message.input:
            check_stop(session)  # 03：召回前检查，原始用户输入由中断方补记。
            user_message = {"role": "user", "content": message.input}
            relevant_memories = await load_memories(self.client, [*memory_messages(session), user_message], self.config)
            check_stop(session)  # 04：丢弃中断后返回的召回结果。
        self.session_manager.record_pending_inputs(session, relevant_memories)

    # 核心
    async def run_turn(self, inbound_message: InboundMessage) -> str:
        """由调用方取得会话占用并恢复工具后，先检测压缩，再落盘输入并循环执行本轮。

        Args:
            inbound_message (InboundMessage): 本轮首条请求，固定工具的来源和回复目标。

        Returns:
            str: 正常结束时的最终正文，供调用方补发给尚未收到回答的创建入口。
        """
        session = self.session_manager.get(inbound_message.session_id)
        turn_context = session.active_turn
        
        # 每次调用对应一个用户 turn，计划仅在本轮工具循环内共用，不跨 turn 保留。
        # 当前通道未提供工作目录，在 turn 入口取常驻进程的当前目录, 后面再优化
        tool_context = ToolContext(
            plan=Plan(), cwd=Path.cwd().resolve(), origin=inbound_message.origin, session_id=session.id,
        )
        # 主动任务可能临时由其他入口接管，不能把文件发给当前接管者。
        if inbound_message.source == InputSource.USER:
            tool_context.send_attachment = partial(self.session_manager.send_attachment, session, inbound_message)
        
        # ToolManager 已在启动阶段注册工具，核心循环不处理初始化任务。
        available_tools = self.tool_manager.get_schemas()
        
        # 入口已补齐上次中断的工具调用，检测上一轮留下的上下文是否需要自动压缩。
        await self.compactor.maybe_compact(
            session,
            phase="pre_turn",
            tools=available_tools,
            inbound_message=inbound_message,
        )
        # 在压缩后才加入用户输入，避免用户消息被压缩掉
        await self._append_turn_input(session, inbound_message)
        messages = session.messages
        # 固定本轮使用的模型名称，也用于持久化元信息；优先采用当前会话绑定的 model_info。
        model_name = session.model_info.name if session.model_info is not None else self.config.model
        
        while True:
            check_stop(session)  # 05：每次主模型请求前检查。
            # 追加steer消息
            self.session_manager.record_pending_inputs(session)

            # 发送当前对话，请求模型继续推理或调用工具。
            turn_context.llm_request_task = asyncio.create_task(self.client.responses.create(
                model=model_name, instructions=SYSTEM_PROMPT, input=messages, tools=available_tools, parallel_tool_calls=True
            ))
            try:
                response = await turn_context.llm_request_task
            except asyncio.CancelledError:
                if turn_context.stop_finished is not None or turn_context.task.cancelling() or not turn_context.pending_inputs:
                    raise
                
                # steer 取消当前模型请求，保留本轮的 Plan 和工具上下文。
                continue
            finally:
                turn_context.llm_request_task = None

            check_stop(session)  # 06：接受主模型输出前检查，跳过迟到的整批输出。
            # 请求已返回，但在接受响应前收到 steer，需追加 不执行
            if turn_context.pending_inputs:
                continue
            log_llm_usage("主对话", response)

            try:
                # 发送事件
                primary_recipient = await self.session_manager.dispatch_items(inbound_message, response.output)
            finally:
                # 发送期间被取消也提交已接受的响应，在工具结果追加前建立用量基准。
                self.session_manager.record_items(session, response.output, model_name=model_name)
                self.session_manager.record_usage(session, "main", response.usage)

            check_stop(session)  # 07：保留已记录的响应，跳过工具批次和 Stop Hook。
            # 从模型本轮输出中筛选所有函数工具调用；托管工具已由模型服务端执行。
            tool_calls = [item for item in response.output if item.type == "function_call"]

            # 没有工具调用时，模型已经给出最终答案，检查 Stop Hook 是否要求续跑。
            if tool_calls:
                # 工具请求已随响应保存，批内结果由 ToolManager 按原顺序发送并落盘。
                await self.tool_manager.execute_batch(tool_calls, tool_context, session, inbound_message)
            elif not turn_context.pending_inputs:
                extra_input = self.hook_manager.trigger("Stop", messages)
                # 后续可扩展点，不简单以不调用工具为结束标志
                if extra_input is None:
                    break

                # Harness 的续跑要求以 developer 消息追加，与真实用户输入区分。
                extra_message = {"role": "developer", "content": extra_input}
                try:
                    await self.session_manager.dispatch_items(inbound_message, [extra_message])
                finally:
                    self.session_manager.record_items(session, [extra_message])

            # 本轮需要下一次普通模型请求前，统一检测上下文是否达到自动压缩阈值。
            await self.compactor.maybe_compact(
                session, phase="mid_turn", tools=available_tools, inbound_message=inbound_message
            )

        # Agent 正常结束后，提取本轮快照，不受后续追加和压缩影响。
        if self.config.long_term_memory_enabled:
            self.background_tasks.append(asyncio.create_task(extract_memories(self.client, deepcopy(memory_messages(session)), self.config)))

        # 仅最终响应参与通知去重，不转发工具、推理或续跑前的中间回答。
        if primary_recipient is not None:
            turn_context.notify_targets.discard(primary_recipient)
        return "\n".join(
            part.text if part.type == "output_text" else part.refusal
            for item in response.output if item.type == "message" and item.role == "assistant"
            for part in item.content if part.type in ("output_text", "refusal")
        )
