import asyncio
import logging
from typing import Any

from src.channels.base import InboundMessage, OutboundType, TextEvent
from src.config import Config
from src.session.session import Session
from src.session.session_manager import SessionManager
from src.tools.local_tools import check_remove_item, deletion_entry, resolve_path
from src.tools.tool import ToolContext


# 记录工具审计和审批分支。
logger = logging.getLogger(__name__)


# 第一重闸门的 PowerShell 高危命令关键词组，同组关键词全部命中时直接拒绝执行。
DENY_LIST: list[tuple[str, ...]] = [
    ("format-volume",),
    ("clear-disk",),
    ("initialize-disk",),
    ("stop-computer",),
    ("restart-computer",),
    ("shutdown",),
]


def check_powershell_deny_command(command: str) -> str | None:
    """忽略大小写检查命令是否包含某条硬拒绝规则的全部关键词。"""
    if feedback := check_remove_item(command):
        return feedback
    normalized_command = command.casefold()
    for keywords in DENY_LIST:
        if all(keyword in normalized_command for keyword in keywords):
            return "系统消息：该命令是高危命令，不允许执行，请检查命令合理性或向用户反馈。"
    return None


def is_outside_allowed_dirs(path: str | None, config: Config, context: ToolContext) -> bool:
    """以本轮工作目录解析指定路径，判断它是否在所有允许目录之外。"""
    resolved_path = resolve_path(path if path is not None else ".", context)
    return not any(resolved_path.is_relative_to(root) for root in (context.cwd, *config.allowed_dirs))


def delete_requires_approval(args: dict[str, Any], config: Config, context: ToolContext) -> bool:
    """逐项检查实际要删除的目录项，任一路径越界就审批整批请求。"""
    roots = (context.cwd, *config.allowed_dirs)
    for path in args.get("paths", []):
        try:
            entry = deletion_entry(path, context)
        except (ValueError, TypeError):
            # 没有有效目录项的参数交给删除工具逐项报错。
            continue
        if not any(entry.is_relative_to(root) for root in roots):
            return True
    return False


# 第二重闸门的敏感操作规则，命中后需要进入用户审批流程。
PERMISSION_RULES = [
    {
        "tools": ["read_file", "write_file", "edit_file"],
        "check": lambda args, config, context: is_outside_allowed_dirs(args.get("path"), config, context),
        "message": "访问允许的目录之外的文件夹或文件",
    },
    {
        # 同一批只询问一次，拒绝时连允许目录内的文件也不会上传。
        "tools": ["read_images", "send_file"],
        "check": lambda args, config, context: any(
            is_outside_allowed_dirs(path, config, context) for path in args["paths"]
        ),
        "message": "路径列表包含允许目录之外的文件",
    },
    {
        "tools": ["powershell", "glob"],
        "check": lambda args, config, context: is_outside_allowed_dirs(args.get("workdir"), config, context),
        "message": "工作目录在允许范围之外",
    },
    {
        "tools": ["delete_paths"],
        "check": delete_requires_approval,
        "message": "删除列表包含允许目录之外的文件或目录",
    },
]


def check_approval_required(tool_name: str, tool_args: dict[str, Any], config: Config, context: ToolContext) -> str | None:
    """按照权限规则检查工具调用是否需要用户审批。"""
    for rule in PERMISSION_RULES:
        if tool_name in rule["tools"] and rule["check"](tool_args, config, context):
            return rule["message"]
    return None


async def request_tool_approval(
    tool_name: str, arguments: dict[str, Any], session: Session,
    inbound_message: InboundMessage, session_manager: SessionManager,
) -> str | None:
    """在同一会话内排队等待用户审批，返回 None 表示通过，返回字符串作为工具结果。"""
    async with session.approval_lock:
        # 08：等待审批锁期间可能已收到中断，不再创建审批或发送提示。
        if session.active_turn.stop_finished is not None:
            return "本次中断，工具未执行"
        if not session_manager.can_interact(session.owner, session.id):
            logger.warning("会话没有可交互的审批入口：session=%s", session.id)
            return "当前会话没有可交互的审批入口，工具未执行。请向用户说明。"
        pending_approval = asyncio.get_running_loop().create_future()
        session.pending_approval = pending_approval
        try:
            sent = await session_manager.send_turn_event(
                session, inbound_message, TextEvent(type=OutboundType.REQUEST_APPROVAL, text=f"模型请求调用工具 {tool_name} ，参数：{arguments}\n请输入 yes 或 no进行审核")
            )
            if not sent:
                return "该工具请求敏感，需用户审核，但审核提示发送失败，工具未执行。"
            return None if await pending_approval else "该工具请求敏感，经用户审核，用户拒绝了本次工具请求。"
        finally:
            session.pending_approval = None


async def audit_tool_request(
    tool_name: str, tool_args: dict[str, Any], config: Config, context: ToolContext,
    session: Session, inbound_message: InboundMessage, session_manager: SessionManager,
) -> str | None:
    """依次检查执行条件和审批规则，只有通过后才进入工具执行。

    Args:
        tool_name (str): 模型请求调用的工具名。
        tool_args (dict[str, Any]): 已解析的工具参数。
        config (Config): 提供允许访问的目录。
        context (ToolContext): 本轮工作目录和可用的回复能力。
        session (Session): 执行会话，记录待完成的调用和审批状态。
        inbound_message (InboundMessage): 本轮首条请求。
        session_manager (SessionManager): 向本轮交互者发送审批请求。

    Returns:
        str | None: 被拒绝时返回原因，允许执行时返回 None。
    """
    if tool_name == "send_file":
        # 主动任务不应向临时接管者请求文件外发审批。
        if context.send_attachment is None:
            return "主动任务不支持发送附件。"
        # 本批调用在执行前已全部登记。其他调用尚未交回结果时，目标路径上可能仍是旧稿。
        if len(session.pending_calls) > 1:
            logger.warning("文件交付需单独执行：session=%s", session.id)
            return "请先核对其他工具的执行结果，再单独调用一次 send_file 交付成品。本次未发送。"

    if tool_name == "powershell":
        feedback = check_powershell_deny_command(str(tool_args.get("command", "")))
        if feedback is not None:
            logger.warning("工具请求 %s（参数：%r）被安全检查拒绝：%s", tool_name, tool_args, feedback)
            return feedback
    feedback = check_approval_required(tool_name, tool_args, config, context)
    if feedback is not None:
        logger.warning("工具请求 %s（参数：%r）需要用户审批：%s", tool_name, tool_args, feedback)
        return await request_tool_approval(tool_name, tool_args, session, inbound_message, session_manager)
    return None
