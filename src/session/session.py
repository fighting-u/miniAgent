from asyncio import Future, Lock, Task
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from aiorwlock import RWLock
from openai.types.responses import Response

from src.channels.base import InboundMessage, InputSource, ReplyTarget
from src.models.registry import ModelInfo


class TurnType(Enum):
    """聊天包含自动压缩，手动压缩单独占用会话。"""

    NORMAL = "normal"  # 普通聊天，允许同轮追加。
    COMPACT = "compact"  # 手动压缩，只允许排队。


@dataclass
class SessionTokenUsage:
    """保存用于窗口判断的主请求计数，以及会话已记录的实际消耗。"""

    last_total_tokens: int | None = None  # 上次普通主响应的 usage.total_tokens；安装新历史后清空。
    covered_items: int = 0  # 上次普通主响应的 last_total_tokens 已覆盖的消息数。
    total_reported_tokens: int = 0  # 该会话总历史消耗的token数，包括主请求与压缩，长期记忆检索和提取的不包括


class TurnInterrupted(Exception):
    """检查点发现中断请求，退出当前聊天或手动压缩。"""


@dataclass
class TurnContext:
    """本轮工作和中断处理方共享的临时状态。"""

    turn_type: TurnType  # 聊天或手动压缩。
    # NORMAL时记录run_turn()， compact时记录compact()
    task: Task[str | None] | None = None
    llm_request_task: Task[Response] | None = None  # 仅主模型请求可被 steer 取消。
    pending_inputs: deque[InboundMessage] = field(default_factory=deque)  # 本轮未记录的首条输入和 steer。
    # 首次中断时创建，结果表示收尾是否成功；两层作用，1是标记是否中断，2是判断中断操作是否已经完成
    stop_finished: Future[bool] | None = None
    notify_targets: set[ReplyTarget] = field(default_factory=set)  # 本轮定时任务的额外通知入口。

    def accept_input(self, message: InboundMessage) -> None:
        """首条输入和成功并入本轮的追加输入统一登记，排队期间不登记。"""
        self.pending_inputs.append(message)
        if message.source == InputSource.SCHEDULED:
            self.notify_targets.add(message.origin)


@dataclass
class Session:
    """单个会话的内存结构"""

    path: Path  # 本会话 JSONL 路径，文件名作为会话标识。
    messages: list[Any] = field(default_factory=list)  # 当前有效模型上下文。
    ordinal: int = 0  # 下一条持久化记录的序号。
    turn_id: int = -1  # 普通聊天开始前递增，首次为 0，轮前自动压缩沿用本轮编号。
    # 新会话首次写入时独占创建文件，已有会话继续追加。
    persisted: bool = True  # 文件是否已创建；新建时显式设置为 False。
    # 尚未收到结果的工具调用；用于中断恢复，绝不自动重放工具。
    pending_calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    owner: ReplyTarget | None = None  # 交互占有者，后台独占时可为空。
    expires_at: float = 0.0  # 单调时间的过期时刻；当前轮执行期间为无限大。
    pending_approval: Future[bool] | None = None  # 等待用户审核敏感工具请求
    tool_lock: RWLock = field(default_factory=RWLock)  # 同一会话内共享工具执行读写锁。
    approval_lock: Lock = field(default_factory=Lock)  # 同一时间只向用户展示一个待审批请求。
    token_usage: SessionTokenUsage = field(default_factory=SessionTokenUsage)  # 主请求窗口计数基准与累计实际消耗。
    summary_index: int | None = None  # 最近一次 compacted 末项摘要在有效历史中的位置；无压缩时为 None。
    model_info: ModelInfo | None = None  # 本会话当前使用的模型静态元信息，支持按会话切换模型。
    active_turn: TurnContext | None = None  # 中断补记完成前仍占用会话。
    queued_inputs: deque[InboundMessage] = field(default_factory=deque)  # 等待独立开启轮次的原请求。

    @property
    def id(self) -> str:
        """使用 JSONL 文件名中的 UUID 作为会话标识。"""
        return self.path.stem


def check_stop(session: Session) -> None:
    """在压缩、召回、模型和工具批次的检查点结束已中断的轮次。"""
    if session.active_turn.stop_finished is not None:
        raise TurnInterrupted
