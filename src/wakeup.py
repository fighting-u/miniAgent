"""定时计划和事件订阅共用的委托数据与主动消息构造。"""

from dataclasses import dataclass
from typing import Literal

from uuid6 import uuid7

from src.channels.base import InboundMessage, InboundType, InputSource, ReplyTarget


# current 沿用创建会话，new 每次触发时由消息处理器新建会话。
SessionMode = Literal["current", "new"]


@dataclass(frozen=True)
class WakeupInput:
    """随计划或订阅持久化，创建会话决定管理范围，入口用于通知。"""

    origin: ReplyTarget
    creator_session_id: str
    session_mode: SessionMode
    instruction: str


def build_wakeup_message(payload: WakeupInput, event_context: str | None = None) -> InboundMessage:
    """
    根据用户预先委托的指令生成独立请求，保留触发当时的事实。

    每次调用都生成新的请求 ID。current 模式使用创建会话的 ID，new 模式将
    会话 ID 留空，由消息处理器在执行时创建会话。两种模式都保留原通知入口。

    Args:
        payload (WakeupInput): 随计划或订阅保存的通知入口、创建会话 ID、执行模式和任务指令。
        event_context (str | None): 监听器整理的本次触发信息，定时任务无需传入。

    Returns:
        InboundMessage: 标记为 AUTOMATIC 的聊天请求，尚未提交给 Agent。
    """
    text = payload.instruction
    if event_context:
        text += f"\n\n触发信息\n{event_context}"

    return InboundMessage(
        request_id=str(uuid7()),
        channel_id=payload.origin.channel_id,
        reply_target=payload.origin.reply_target,
        session_id=payload.creator_session_id if payload.session_mode == "current" else "",
        input=text,
        type=InboundType.CHAT,
        source=InputSource.AUTOMATIC,
    )
