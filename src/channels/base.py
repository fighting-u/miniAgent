import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable

from src.session.session import SessionEntry


# 通道注册和输出分发使用的诊断日志。
logger = logging.getLogger(__name__)


class InboundType(str, Enum):
    """区分普通对话、文本命令和客户端主动查询。"""

    CHAT = "chat"  # 普通问题，执行一轮 Agent。
    COMMAND = "command"  # 斜杠命令，统一解析处理。
    GET_HISTORY = "get_history"  # 查询指定会话的历史快照。
    LIST_SESSIONS = "list_sessions"  # 查询可选择的会话列表。


def input_type(text: str) -> InboundType:
    """按文本前缀区分普通对话和斜杠命令，供各入口共用。"""
    return InboundType.COMMAND if text.startswith("/") else InboundType.CHAT


@dataclass
class InboundMessage:
    """通道转换后的统一输入，回复地址由接收通道绑定。"""

    request_id: str  # 本次输入的请求标识。
    channel_id: str  # 接收输入的通道实例标识。
    reply_target: str  # 通道内部的连接或聊天目标。
    session_id: str  # 本次输入所属会话；首次连接时允许为空。
    input: str  # 普通问题或斜杠命令。
    type: InboundType  # 请求目的；历史和列表查询不使用 input。


class OutboundType(str, Enum):
    """通道输出事件类型，与 InboundType 对应。"""

    SESSION = "session"  # 会话切换，入口更新 session_id 并重绘。
    SESSION_HISTORY = "session_history"  # 只读历史快照。
    SESSIONS = "sessions"  # 会话列表。
    SESSION_CREATED = "session_created"  # 首次聊天创建会话，只回传 ID。
    ITEMS = "items"  # 已落盘的模型输出、工具结果等消息项。
    STATUS = "status"  # 状态提示。
    ERROR = "error"  # 错误提示。
    REQUEST_APPROVAL = "request_approval"  # 工具审批请求。
    USAGE_SUMMARY = "usage_summary"  # 本轮用量摘要。
    DONE = "done"  # 本次请求结束。


@dataclass(kw_only=True)
class OutboundEvent:
    """所有输出事件的基类；SESSION_CREATED、DONE 无负载，直接使用。"""

    type: OutboundType  # 事件类型。
    request_id: str = ""  # 关联请求，由 MessageDispatcher 发送前回填。
    session_id: str = ""  # 所属会话，由 MessageDispatcher 发送前回填。


@dataclass(kw_only=True)
class TextEvent(OutboundEvent):
    """STATUS / ERROR / REQUEST_APPROVAL / USAGE_SUMMARY：只携带展示文本。"""

    text: str  # 展示给用户的文本。


@dataclass(kw_only=True)
class ItemsEvent(OutboundEvent):
    """ITEMS：已持久化的消息项，供入口按需展示。"""

    type: OutboundType = OutboundType.ITEMS
    items: list[dict[str, Any]]  # 已序列化的原始消息项。


@dataclass(kw_only=True)
class SessionEvent(OutboundEvent):
    """SESSION / SESSION_HISTORY：会话切换或只读历史快照。"""

    title: str  # 展示标题。
    items: list[dict[str, Any]]  # 历史消息项。
    model: str  # 当前模型名，终端首次创建 UI 使用。
    workdir: str  # 常驻端工作目录，终端首次创建 UI 使用。


@dataclass(kw_only=True)
class SessionListEvent(OutboundEvent):
    """SESSIONS：可选择的会话列表。"""

    type: OutboundType = OutboundType.SESSIONS
    sessions: list[SessionEntry]  # 最近写入优先的会话列表。


# 通道同步提交输入；Runtime 内部调度任务，不返回任务对象。
Submit = Callable[[InboundMessage], None]


# 不定义receive抽象方法，因为1通道监听输入是通道自己的事，receive参数不好统一；
# 2没有别的组件会去调用receive方法；提供了submit回调函数就已经保证了统一的提交
class Channel(ABC):
    """通道统一接口，不限定主动连接或被动监听。"""

    def __init__(self, channel_id: str, submit: Submit) -> None:
        """保存实例标识和提交回调，协议输入直接交给 Runtime 调度。"""
        self.channel_id = channel_id
        self.submit = submit  # 只调用提交接口，不持有 Runtime 对象。

    @abstractmethod
    async def start(self) -> bool:
        """启动协议连接或监听；成功返回 True，可跳过的连接失败返回 False。"""

    @abstractmethod
    async def send(self, reply_target: str, event: OutboundEvent) -> None:
        """向本通道内的指定目标发送事件。"""

    @abstractmethod
    async def stop(self) -> None:
        """关闭连接并清理通道资源。"""


class MessageDispatcher:
    """按通道实例标识查找发送实现。"""

    def __init__(self) -> None:
        """创建通道实例的注册表，启动前注册以支持即时回复。"""
        self.channels: dict[str, Channel] = {}

    async def send_status(self, message: InboundMessage, text: str) -> None:
        """向当前请求入口发送状态提示事件。"""
        await self.send(message, TextEvent(type=OutboundType.STATUS, text=text))

    async def send_done(self, message: InboundMessage) -> None:
        """通知入口当前请求已结束。"""
        await self.send(message, OutboundEvent(type=OutboundType.DONE))

    async def send(self, message: InboundMessage, event: OutboundEvent) -> bool:
        """回填请求关联信息并发送；断线不会向上中断 Agent。"""
        event.request_id = message.request_id
        event.session_id = message.session_id
        try:
            await self.channels[message.channel_id].send(message.reply_target, event)
            return True
        except Exception:
            logger.warning("事件发送失败：request=%s session=%s channel=%s target=%s",
                           message.request_id, message.session_id, message.channel_id,
                           message.reply_target, exc_info=True)
            return False
