import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


# 通道注册和输出分发使用的诊断日志。
logger = logging.getLogger(__name__)


class InboundType(str, Enum):
    """区分用户输入文本和客户端主动查询。"""

    CHAT = "chat"  # 用户输入（普通问题、附件、斜杠命令或审批答复）。
    GET_HISTORY = "get_history"  # 查询指定会话的历史快照。
    LIST_SESSIONS = "list_sessions"  # 查询可选择的会话列表。


@dataclass(frozen=True)
class ReplyTarget:
    """唯一标识通道中的一个实际回复目标。"""

    channel_id: str
    reply_target: str


class InputSource(str, Enum):
    """输入来源仅由后端指定。"""

    USER = "user"
    AUTOMATIC = "automatic"  # 定时计划和事件订阅触发的主动请求。


@dataclass(frozen=True)
class Attachment:
    """渠道和工具共用的本地文件引用，不携带平台下载地址或鉴权信息。"""

    path: Path  # 文件的绝对路径，供模型和工具重新读取。
    name: str  # 展示给用户的文件名。
    mime_type: str  # 图片按文件内容确认，其他文件按扩展名分类。

    @property
    def is_image(self) -> bool:
        """判断该附件能否作为图片交给模型和渠道。

        Returns:
            bool: 仅经过内容检查的图片使用 image/* 类型。
        """
        return self.mime_type.startswith("image/")


@dataclass
class InboundMessage:
    """通道转换后的统一输入，回复地址由接收通道绑定。"""

    request_id: str  # 本次输入的请求标识。
    channel_id: str  # 接收输入的通道实例标识。
    reply_target: str  # 通道内部的连接或聊天目标。
    session_id: str  # 本次输入所属会话；首次连接或/new后第一次为空。
    input: str  # 普通问题或斜杠命令。
    type: InboundType  # 请求目的；历史和列表查询不使用 input。
    source: InputSource = InputSource.USER
    attachments: list[Attachment] = field(default_factory=list)  # 按本条消息中的顺序保存。

    @property
    def origin(self) -> ReplyTarget:
        """原始请求入口，主动消息保留计划或订阅的创建入口。"""
        return ReplyTarget(self.channel_id, self.reply_target)

    @property
    def queue_text(self) -> str:
        """
        队列展示标识不写入原指令。
        比如：
        消息排队等候中：
        1. 帮我分析代码
        2. [主动任务] 提醒我开会

        Returns:
            str: 纯附件也显示文件名，不展示本地目录或图片编码。
        """
        if self.source == InputSource.AUTOMATIC:
            return f"[主动任务] {self.input}"
        labels = [f"[附件] {item.name}" for item in self.attachments]
        return " ".join([self.input, *labels]).strip()


# todo: 后期优化
class OutboundType(str, Enum):
    """通道输出事件类型，与 InboundType 对应。"""

    SESSION = "session"  # 会话切换，入口更新 session_id 并重绘。
    SESSION_HISTORY = "session_history"  # 只读历史快照。
    SESSIONS = "sessions"  # 会话列表。
    SESSION_CREATED = "session_created"  # 首次聊天创建会话，只回传 ID。
    ITEMS = "items"  # 供渠道展示的模型输出、工具结果等消息项。
    ATTACHMENT = "attachment"  # 工具明确交付的单个文件，按文件确认发送结果。
    STATUS = "status"  # 状态提示。
    QUEUE_RETURNED = "queue_returned"  # 中断时退回尚未执行的消息。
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


class AttachmentStatus(Enum):
    """一次附件交付的结果，工具据此决定是否继续发送后续文件。"""

    SENT = "已发送"
    DISPLAYED = "已向终端展示路径"
    UNKNOWN = "发送结果未确认"
    STOPPED = "已中断，尚未尝试"


@dataclass(kw_only=True)
class AttachmentEvent(OutboundEvent):
    """一次只发送一个文件，便于批量交付时准确记录失败位置。"""

    type: OutboundType = OutboundType.ATTACHMENT
    attachment: Attachment


@dataclass(kw_only=True)
class ItemsEvent(OutboundEvent):
    """ITEMS：供入口按需展示的消息项，发送时可能尚未写入历史。"""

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
class QueueReturnedEvent(OutboundEvent):
    """按原排队顺序退回完整消息，由渠道决定如何展示。"""

    type: OutboundType = OutboundType.QUEUE_RETURNED
    messages: list[str]  # 仅在有排队消息需要退回时发送。


@dataclass
class SessionEntry:
    """会话列表中的一项，供入口展示和选择，不暴露存储路径。"""

    id: str  # 会话标识，即 JSONL 文件名。
    updated_at: float  # 最近写入时间戳（文件修改时间）。
    preview: str  # 首条用户输入的截断预览。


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
    def is_available(self, reply_target: str) -> bool:
        """目标当前能否收发交互事件。"""

    @abstractmethod
    async def send(self, reply_target: str, event: OutboundEvent) -> None:
        """向本通道内的指定目标发送事件。

        Args:
            reply_target (str): 通道内部的连接或聊天目标。
            event (OutboundEvent): 待发送的事件。附件不支持或未获确认时必须抛出异常。

        Returns:
            None: 附件仅在渠道确认交付后返回，分发器据此判断是否继续发送。
        """

    @abstractmethod
    async def stop(self) -> None:
        """关闭连接并清理通道资源。"""


class MessageDispatcher:
    """按通道实例标识查找发送实现。"""

    def __init__(self) -> None:
        """创建通道实例的注册表，启动前注册以支持即时回复。"""
        self.channels: dict[str, Channel] = {}

    async def send(self, inbound_message: InboundMessage, event: OutboundEvent) -> bool:
        """回填请求关联信息并发送；断线不会向上中断 Agent。"""
        event.request_id = inbound_message.request_id
        event.session_id = inbound_message.session_id
        return await self._deliver(inbound_message.origin, event)

    async def push(self, target: ReplyTarget, event: OutboundEvent) -> bool:
        """主动事件只携带执行会话，不关联用户请求。"""
        event.request_id = ""
        return await self._deliver(target, event)

    async def _deliver(self, target: ReplyTarget, event: OutboundEvent) -> bool:
        """回复和主动推送统一处理投递异常。"""
        try:
            await self.channels[target.channel_id].send(target.reply_target, event)
            return True
        except Exception:
            logger.warning("事件发送失败：request=%s session=%s channel=%s target=%s",
                           event.request_id, event.session_id, target.channel_id, target.reply_target, exc_info=True)
            return False
