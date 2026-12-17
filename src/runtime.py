import asyncio
import logging
from pathlib import Path

from openai import AsyncOpenAI

from src.channels.base import InboundMessage, MessageDispatcher
from src.channels.manager import ChannelManager
from src.compact.compactor import ContextCompactor
from src.config import Config, PROJECT_ROOT
from src.events.manager import EventManager
from src.hook.hook import HookManager
from src.message_process.message_processor import MessageProcessor
from src.schedule.manager import ScheduleManager
from src.session.session_manager import SessionManager
from src.session.storage import SESSION_DIR_NAME
from src.tools.tool_manager import ToolManager

# 记录常驻服务的启停和任务收尾。
logger = logging.getLogger(__name__)


class AgentRuntime:
    """组装共享资源并协调请求任务与常驻服务的生命周期。"""

    def __init__(self, config: Config) -> None:
        """保存统一配置，管理 Agent 资源、通道、会话与事件分发的完整生命周期。"""
        self.config = config
        if not config.api_key or not config.model.strip():
            raise ValueError(f"请在 config.yaml 配置 model，并设置 {config.api_key_env} 环境变量")
        self.client = AsyncOpenAI(api_key=config.api_key, base_url=config.base_url)  # 构造客户端，stop 时关闭。
        self.requests: dict[asyncio.Task, InboundMessage] = {}  # 跟踪已接受的输入任务，退出时等待完成。
        self.message_dispatcher = MessageDispatcher()
        self.session_manager = SessionManager(PROJECT_ROOT / SESSION_DIR_NAME, config, self.message_dispatcher)  # 管理会话历史、存储和入口绑定。
        self.hook_manager = HookManager(config)  # 管理全局 Hook 的注册与触发。
        self.session_manager.root.mkdir(parents=True, exist_ok=True)
        db_path = self.session_manager.root / "schedules.sqlite3"
        self.schedule_manager = ScheduleManager(self.submit, f"sqlite:///{db_path.as_posix()}")
        self.event_manager = EventManager(self.submit, db_path, config.price_poll_interval)
        # 共享工具管理器，start 时注册工具并建立 MCP 连接。
        self.tool_manager = ToolManager(config, self.session_manager, self.hook_manager, self.schedule_manager, self.event_manager)
        self.compactor = ContextCompactor(self.client, config, self.session_manager)  # 全局共享上下文压缩器。
        self.channels = ChannelManager(config, self.message_dispatcher, self.submit, self.session_manager)  # 共享配置和消息分发器，并传入提交回调。
        # 保留本进程创建的后台记忆任务，退出前显式等待并收集异常。
        self.background_tasks: list[asyncio.Task] = []
        # todo：传那么多参数，是否会太乱以及不易维护？配置集中传入，资源由runtime管理。
        self.message_processor = MessageProcessor(
            config=config,
            client=self.client,
            tool_manager=self.tool_manager,
            session_manager=self.session_manager,
            compactor=self.compactor,
            hook_manager=self.hook_manager,
            requests=self.requests,
            background_tasks=self.background_tasks,
        )

    async def start(self) -> None:
        """会话按入口选择懒加载，先准备工具再启动通道。"""
        # 通道收到输入后立即提交，先准备工具，保证请求执行时工具已就绪。
        await self.tool_manager.start()
        await self.channels.start()
        self.schedule_manager.start()  # 等所有渠道就绪后再处理定时任务。
        self.event_manager.start()
        logger.info("AgentRuntime 已启动：model=%s cwd=%s", self.config.model, Path.cwd().resolve())

    def submit(self, inbound_message: InboundMessage) -> None:
        """只创建和登记输入任务，提交后立即返回，不等待业务处理。"""
        task = asyncio.create_task(self.message_processor.process_message(inbound_message), name=f"message-{inbound_message.channel_id}")
        self.requests[task] = inbound_message
        task.add_done_callback(self.requests.pop)

    async def stop(self) -> None:
        """并发中断所有活跃会话，等待请求和后台任务退出后关闭通道及共享资源。"""
        self.message_processor.closing = True
        self.schedule_manager.stop()

        try:
            await self.event_manager.stop()  # 先停止生成新请求，再处理已经提交的消息。
            try:
                sessions = [session for session in self.session_manager.sessions.values() if session.active_turn is not None]
                results = await asyncio.gather(
                    *(self.message_processor.interrupt_turn(session) for session in sessions),
                    return_exceptions=True,
                )
                for session, result in zip(sessions, results):
                    if isinstance(result, BaseException):
                        logger.error("关闭时中断会话失败：session=%s", session.id, exc_info=result)
                # 已有 /stop 仍由其原请求补记，通道保持可用直到所有 DONE 发出。
                await self._drain()
            finally:
                await self.channels.stop()
        finally:
            try:
                await self.tool_manager.stop()
            finally:
                await self.client.close()
        logger.info("AgentRuntime 已停止，共享模型与 MCP 资源已关闭")

    async def _drain(self) -> None:
        """等待已接受请求和后台记忆任务，保持客户端可用到最后。"""
        if self.background_tasks:
            results = await asyncio.gather(*self.background_tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    logger.warning("后台记忆提取任务未正常完成：%s", result)
            self.background_tasks.clear()
        # 等待后台任务期间也可能收到请求，最后收齐关闭提示和各自的 DONE。
        while self.requests:
            await asyncio.gather(*list(self.requests), return_exceptions=True)
