import json
import logging
import math
from copy import deepcopy
from pathlib import Path
from time import monotonic
from typing import Any

from uuid6 import uuid7

from src.channels.base import (
    Attachment, AttachmentEvent, AttachmentStatus, InboundMessage, InputSource, ItemsEvent, MessageDispatcher,
    OutboundEvent, ReplyTarget, SessionEntry,
)
from src.common.attachment import OUTGOING_DIR, encode_attachment
from src.common.common import extract_total_tokens, input_image, to_openai_tool_output
from src.config import PROJECT_ROOT, Config
from src.memory.memory import memory_catalog
from src.models.registry import get_model_info
from src.prompt.developer import (
    ATTACHMENT_PREFIX, AUTOMATIC_INPUT_PREFIX, MEMORY_CATALOG_PROMPT, RECALLED_MEMORY_PROMPT, SESSION_PROMPT,
)
from src.session import storage
from src.session.session import Session
from src.tools.skill import SKILLS_DIR_NAME, SkillLoader
from src.tools.tool import text_result

# 会话加载、入口绑定和历史管理的诊断日志。
logger = logging.getLogger(__name__)


def serializable(item: Any) -> Any:
    """转换 SDK 消息项为传输字典，不添加存储专用 metadata。"""
    return item.model_dump(mode="json", by_alias=True, exclude_none=True) if hasattr(item, "model_dump") else item


def build_input_message(message: InboundMessage) -> dict[str, Any]:
    """按来源构造模型输入，首条输入、同轮追加和中断补记共用此入口。

    Args:
        message (InboundMessage): 已经准备好本地附件的完整输入。

    Returns:
        dict[str, Any]: 纯文本沿用原有字符串，附件按收到的顺序组成图文内容块。
    """
    if message.source == InputSource.AUTOMATIC:
        return {"type": "message", "role": "developer", "content": AUTOMATIC_INPUT_PREFIX + message.input}
    if not message.attachments:
        return {"type": "message", "role": "user", "content": message.input}

    blocks: list[dict[str, str]] = []
    if message.input:
        blocks.append({"type": "input_text", "text": message.input})

    for attachment in message.attachments:
        # 路径单独成块，文档按需交给工具读取，压缩去掉图片后也能找到原件。
        image_block = None
        try:
            if attachment.is_image:
                image_block = input_image(attachment.mime_type, encode_attachment(attachment))
            elif not attachment.path.is_file():
                raise FileNotFoundError(attachment.name)
            label = f"{ATTACHMENT_PREFIX}{attachment.name} | {attachment.path}"
        except (OSError, ValueError) as error:
            # 排队期间可能已被用户移走，保留其余材料，避免中断补记再次失败。
            logger.warning("记录输入时附件不可读：request=%s error=%s", message.request_id, type(error).__name__)
            label = f"{ATTACHMENT_PREFIX}{attachment.name} 不可读，请用户补发。"

        blocks.append({"type": "input_text", "text": label})
        if image_block is not None:
            blocks.append(image_block)

    return {"type": "message", "role": "user", "content": blocks}


class SessionManager:
    """管理会话状态与入口绑定，JSONL 操作委托给 storage。"""

    def __init__(self, root: Path, config: Config, message_dispatcher: MessageDispatcher) -> None:
        """接收会话目录和配置，保存占用保留秒数，一次读取绑定，历史按需加载。"""
        self.root = root  # 会话 JSONL 和 bindings 文件所在目录。
        self.config = config  # 构建会话开头的目录权限和长期记忆说明。
        self.message_dispatcher = message_dispatcher  # 向来源通道分发消息事件。
        # 启动时校验默认模型已声明上下文窗口，供新建或加载会话初始化 model_info。
        self.default_model_info = get_model_info(config.model)
        # 写入和恢复都接受基础消息，以及配置中各托管工具对应的调用记录。
        self.message_types = storage.BASE_MESSAGE_TYPES.union(f"{name}_call" for name in config.model_hosted_tools)
        self.session_owner_ttl = config.session_owner_ttl  # 当前轮结束后，原来源继续占用的秒数。
        self.sessions: dict[str, Session] = {}  # 已加载或尚未落盘的会话状态。
        # 终端连接 ID 只在当前进程有效，按配置的实例类型区分，不能依赖通道名称。
        self.terminal_ids: set[str] = {item["id"] for item in config.channels if item["type"] == "terminal"}
        self.bindings_path = root / "bindings"  # 按通道和稳定回复目标分层保存。
        self.defaults_path = root / "terminal_defaults"  # 各终端通道下次打开窗口时采用的默认会话。
        self.bindings: dict[ReplyTarget, str] = {}  # 实际选择，终端连接只在内存中登记。
        self.terminal_defaults: dict[str, str] = {}
        self._load_bindings()

    @staticmethod
    def new_session_id() -> str:
        """只生成会话标识，供 /new 使用，不创建或缓存 Session。"""
        session_id = str(uuid7())
        return session_id

    def get(self, session_id: str) -> Session | None:
        """懒加载获取已有会话"""
        if session_id in self.sessions:
            return self.sessions[session_id]
        entry = next((entry for entry in storage.list_sessions(self.root) if entry["path"].stem == session_id), None)
        if entry is None:
            return None
        session = storage.load(entry["path"], message_types=self.message_types)
        session.model_info = self.default_model_info
        self.sessions[session.id] = session
        logger.info("已加载会话：%s", session.id)
        return session

    def _developer_messages(self, session_id: str) -> list[dict[str, str]]:
        """为新会话或压缩后的历史生成当前环境、技能和可选的记忆目录快照。

        Args:
            session_id (str): 当前会话标识，仅用于确定产物的建议存放位置。

        Returns:
            list[dict[str, str]]: 放在会话开头的 developer 消息。
        """
        cwd = Path.cwd().resolve()
        allowed_dirs = "、".join(str(path) for path in dict.fromkeys((cwd, *self.config.allowed_dirs)))
        content = SESSION_PROMPT.format(
            cwd=cwd, allowed_dirs=allowed_dirs, outgoing_dir=OUTGOING_DIR / session_id,
            skills=SkillLoader(PROJECT_ROOT / SKILLS_DIR_NAME).catalog(),
        )
        messages = [{"type": "message", "role": "developer", "content": content}]
        if self.config.long_term_memory_enabled:
            messages.append({"type": "message", "role": "developer", "content": MEMORY_CATALOG_PROMPT.format(catalog=memory_catalog())})
        return messages

    def get_or_create(self, session_id: str) -> Session:
        """普通对话按 ID 获取或懒创建会话，空 ID 时先生成标识。

        Args:
            session_id (str): 入口选择的会话标识，首次聊天可以为空。

        Returns:
            Session: 已有会话或包含当前环境、产物目录和技能说明的新会话。
        """
        session_id = session_id or self.new_session_id()
        session = self.get(session_id)
        if session is None:
            session = storage.create(self.root, session_id)
            session.messages.extend(self._developer_messages(session.id))
            session.model_info = self.default_model_info
            self.sessions[session.id] = session
            logger.info("首次输入已准备会话：%s", session.id)
        return session

    def list_sessions(self) -> list[SessionEntry]:
        """返回最近写入优先的会话列表，不暴露存储路径。"""
        return [
            SessionEntry(id=entry["path"].stem, updated_at=entry["updated_at"], preview=entry["preview"])
            for entry in storage.list_sessions(self.root)
        ]

    def can_interact(self, target: ReplyTarget | None, session_id: str) -> bool:
        """仅选中该会话且当前可用的入口可以交互，终端启动默认值不参与判断。"""
        if target is None or self.bindings.get(target) != session_id:
            return False
        channel = self.message_dispatcher.channels.get(target.channel_id)
        return channel is not None and channel.is_available(target.reply_target)

    def automatic_target(self, session: Session, origin: ReplyTarget) -> ReplyTarget | None:
        """空闲时优先沿用有效占有者，其次为仍绑定本会话的创建入口。"""
        if session.expires_at > monotonic() and self.can_interact(session.owner, session.id):
            return session.owner
        return origin if self.can_interact(origin, session.id) else None

    def try_acquire_session_lock(self, session: Session, target: ReplyTarget | None) -> bool:
        """消费期间始终独占，后台运行允许没有交互入口。"""
        # 因为是协程，所以不会出现多线程抢夺同一把锁的风险，所以其实没有加锁
        if math.isinf(session.expires_at):
            return False
        if session.owner != target and session.expires_at > monotonic() and self.can_interact(session.owner, session.id):
            return False
        session.owner = target
        session.expires_at = float("inf")
        return True

    def release_session_lock(self, session: Session) -> None:
        """仅为仍可交互的入口保留占用期限。"""
        session.active_turn = None
        if self.can_interact(session.owner, session.id):
            session.expires_at = monotonic() + self.session_owner_ttl
        else:
            session.owner = None
            session.expires_at = 0.0

    async def history(self, session_id: str) -> list[dict[str, Any]]:
        """直接复制历史快照；空标识返回空白，不创建或修改会话。"""
        if not session_id:
            return []
        session = self.get(session_id)
        if session is None:
            raise ValueError("会话不存在或已删除。")
        return deepcopy([serializable(item) for item in session.messages])

    def _load_bindings(self) -> None:
        """启动时恢复稳定入口绑定和终端默认值，跳过已删除的会话。

        旧版按通道保存的终端选择可直接作为启动默认值。旧 QQ 记录缺少 openid，
        无法确定所属用户，需用户通过 /resume 重新选择。
        """
        has_defaults = self.defaults_path.exists()
        if has_defaults:
            self.terminal_defaults = json.loads(self.defaults_path.read_text(encoding="utf-8"))
        if self.bindings_path.exists():
            stored = json.loads(self.bindings_path.read_text(encoding="utf-8"))
            for channel_id, targets in stored.items():
                if isinstance(targets, str):
                    if channel_id in self.terminal_ids:
                        if not has_defaults:
                            self.terminal_defaults[channel_id] = targets
                    elif targets:
                        logger.warning("旧绑定缺少回复目标，请通过 /resume 恢复会话：channel=%s", channel_id)
                    continue
                for reply_target, session_id in targets.items():
                    self.bindings[ReplyTarget(channel_id, reply_target)] = session_id

        # 仅检查文件名，不为恢复绑定读取所有会话内容。
        existing = {path.stem for path in self.root.glob("*/*/*/*.jsonl")}
        self.bindings = {target: sid for target, sid in self.bindings.items() if sid in existing}
        self.terminal_defaults = {key: sid for key, sid in self.terminal_defaults.items() if sid in existing}
        if self.terminal_defaults and not has_defaults:
            self._write_mapping(self.defaults_path, self.terminal_defaults)

    @staticmethod
    def _write_mapping(path: Path, data: dict[str, str] | dict[str, dict[str, str]]) -> None:
        """通过同目录临时文件替换绑定文件，避免写入中断留下不完整的 JSON。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)

    def _save_bindings(self, bindings: dict[ReplyTarget, str]) -> None:
        """将稳定入口按通道和回复目标分组写盘，排除终端连接 UUID。"""
        stored: dict[str, dict[str, str]] = {}
        for target, session_id in bindings.items():
            if target.channel_id not in self.terminal_ids:
                stored.setdefault(target.channel_id, {})[target.reply_target] = session_id
        self._write_mapping(self.bindings_path, stored)

    def disconnect(self, target: ReplyTarget) -> None:
        """移除当前入口的选择。仅释放自己的空闲占用，消费中的会话仍保持独占。"""
        old = self.sessions.get(self.bindings.pop(target, ""))
        if old is not None and old.owner == target and not math.isinf(old.expires_at):
            old.owner = None
            old.expires_at = 0.0

    def _save_terminal_default(self, channel_id: str, session_id: str) -> None:
        """记录下次打开终端窗口时的默认会话，/new 清空该通道的默认值。"""
        if self.terminal_defaults.get(channel_id, "") == session_id:
            return
        defaults = self.terminal_defaults.copy()
        if session_id:
            defaults[channel_id] = session_id
        else:
            defaults.pop(channel_id)
        self._write_mapping(self.defaults_path, defaults)
        self.terminal_defaults = defaults

    def bind(self, target: ReplyTarget, session_id: str, *, persist: bool = True) -> None:
        """更新入口当前选择，空 ID 表示清除绑定。

        Args:
            target (ReplyTarget): QQ 用户或具体终端窗口。
            session_id (str): 入口选择的会话 ID。
            persist (bool): 终端菜单查询历史时传 False，仅登记窗口选择。
                后续正常聊天即使没有换绑，也要更新终端启动默认值。
        """
        channel_id = target.channel_id
        if persist and channel_id in self.terminal_ids:
            self._save_terminal_default(channel_id, session_id)
        if self.bindings.get(target, "") == session_id:
            return

        if persist and channel_id not in self.terminal_ids:
            bindings = self.bindings.copy()
            if session_id:
                bindings[target] = session_id
            else:
                bindings.pop(target)
            self._save_bindings(bindings)

        self.disconnect(target)
        if session_id:
            self.bindings[target] = session_id
        logger.info("入口会话选择已更新：channel=%s session=%s", channel_id, session_id)

    def recover_pending_tools(self, session: Session) -> list[dict[str, Any]]:
        """由调用方取得会话占用，补齐中断工具调用结果并追加到内存历史。"""
        if not session.pending_calls:
            return []
        results = storage.recover_pending_tools(session)
        session.messages.extend(results)
        return results

    def record_pending_inputs(self, session: Session, recalled_memories: str = "") -> None:
        """按本轮接收顺序逐条构造输入消息，首次落盘时一并写入会话前缀。"""
        pending = session.active_turn.pending_inputs
        if not pending:
            return
        # todo: 这顺序正确吗？先用户再长期更符合逻辑吧？待调研codex
        items = [build_input_message(request) for request in pending]
        if recalled_memories:
            content = RECALLED_MEMORY_PROMPT.format(memories=recalled_memories)
            items.append({"type": "message", "role": "developer", "content": content})
        # todo: 召回应该发事件，以后完善
        storage.append_items(session, items if session.persisted else [*session.messages, *items])
        session.messages.extend(items)
        pending.clear()

    def record_interrupted_turn(self, session: Session) -> None:
        """原请求退出后补齐历史，最后记录一次供下一轮模型读取的中断说明。"""
        # 上轮遗留项已在接收时恢复，已启动批次在退出前配齐结果。
        for call_id in list(session.pending_calls):
            output = text_result("本次中断，工具未执行", is_error=True)
            self.record_items(session, [to_openai_tool_output(call_id, output)], is_error=True)
        self.record_pending_inputs(session)

        self.record_items(session, [{
            "type": "message",
            "role": "developer",
            "content": (
                "上一次操作被中断。请先查看已有工具结果。对于结果未知的调用，"
                "工具可能已完成、只执行了部分操作或仍在运行。"
                "重试前请先核实实际状态，避免重复修改文件或产生其他重复副作用。"
            ),
        }])

    def record_items(
        self,
        session: Session,
        items: list[Any],
        *,
        model_name: str | None = None,
        is_error: bool | None = None,
    ) -> None:
        """同步落盘普通消息，成功后按相同顺序更新内存历史。"""
        # todo: 落盘也是协程异步比较好吧？
        storage.append_items(session, items, model_name=model_name, is_error=is_error, message_types=self.message_types)
        session.messages.extend(items)

    async def send_turn_event(
        self, session: Session, request: InboundMessage, event: OutboundEvent,
    ) -> ReplyTarget | None:
        """普通轮回复原请求，主动任务只推送给实时交互者，返回实际接手事件的入口。"""
        if request.source == InputSource.USER:
            return request.origin if await self.message_dispatcher.send(request, event) else None
        target = session.owner
        if target is None or not self.can_interact(target, session.id):
            return None
        event.session_id = session.id
        return target if await self.message_dispatcher.push(target, event) else None

    async def send_attachment(
        self, session: Session, request: InboundMessage, attachment: Attachment,
    ) -> AttachmentStatus:
        """向发起本轮的用户交付一个文件，沿用本轮的事件分发路径。

        Args:
            session (Session): 当前会话，用于检查两次发送之间是否收到中断。
            request (InboundMessage): 本轮首条用户请求，追加消息和审批答复不会改变回复目标。
            attachment (Attachment): 已通过外发检查的本地附件。

        Returns:
            AttachmentStatus: 区分实际发送、终端展示、投递未确认以及中断未发送。
        """
        # /stop 会先设置标记，再给执行中的工具留出收尾时间。此时不再启动下一次上传。
        if session.active_turn.stop_finished is not None:
            return AttachmentStatus.STOPPED

        target = await self.send_turn_event(session, request, AttachmentEvent(attachment=attachment))
        if target is None:
            return AttachmentStatus.UNKNOWN
        if target.channel_id in self.terminal_ids:
            return AttachmentStatus.DISPLAYED
        return AttachmentStatus.SENT

    async def dispatch_items(
        self, inbound_message: InboundMessage, items: list[Any], *, output_preview: str | None = None,
    ) -> ReplyTarget | None:
        """序列化并发送展示事件，工具预览仅替换事件中的输出。"""
        event_items = [{**item, "output": output_preview} if output_preview is not None else serializable(item) for item in items]
        return await self.send_turn_event(self.sessions[inbound_message.session_id], inbound_message, ItemsEvent(items=event_items))

    def record_usage(self, session: Session, source: str, usage: Any) -> None:
        """持久化响应实际报告的 token 用量并更新内存基准与累计数；缺 usage 时不编造记录。"""
        request_total_tokens = extract_total_tokens(usage)
        if request_total_tokens is None:
            return
        storage.append_token_usage(session, source=source, request_total_tokens=request_total_tokens)
        session.token_usage.total_reported_tokens += request_total_tokens
        # 分正常请求(main) 和 压缩compact请求 2类，compact就更新上次普通主响应的 token 数和已计算的消息数
        if source == "main":
            session.token_usage.last_total_tokens = request_total_tokens
            session.token_usage.covered_items = len(session.messages)

    def install_compacted(self, session: Session, replacement: list[dict[str, Any]], summary_tokens: int | None) -> None:
        """先向 JSONL 提交 compacted 检查点，落盘成功后原地替换内存历史并清空旧主基准。

        Args:
            session (Session): 当前会话，继续沿用原有的交付目录。
            replacement (list[dict[str, Any]]): 压缩保留的用户消息和交接摘要。
            summary_tokens (int | None): 服务端上报的摘要用量，未上报时为空。

        Returns:
            None: 历史替换成功后更新摘要位置和用量统计。
        """
        new_total = session.token_usage.total_reported_tokens + (summary_tokens or 0)
        replacement = [*self._developer_messages(session.id), *replacement]
        storage.append_compacted(session, replacement, summary_tokens=summary_tokens, total_reported_tokens=new_total)
        session.messages[:] = replacement
        session.summary_index = len(replacement) - 1
        session.token_usage.last_total_tokens = None
        session.token_usage.covered_items = 0
        session.token_usage.total_reported_tokens = new_total

    def reload(self, session: Session) -> None:
        """执行出错后恢复最后落盘的状态，保留来源占用信息，未落盘时撤销首轮编号。"""
        if not session.persisted:
            session.turn_id = -1
            return
        loaded = storage.load(session.path, message_types=self.message_types)
        session.messages[:] = loaded.messages
        session.ordinal = loaded.ordinal
        session.turn_id = loaded.turn_id
        session.persisted = loaded.persisted
        session.pending_calls = loaded.pending_calls
        session.token_usage = loaded.token_usage
        session.summary_index = loaded.summary_index

    def delete(self, del_session_id: str) -> list[ReplyTarget]:
        """删除没有执行中任务的会话，并清除所有指向该会话的持久化绑定。

        Args:
            del_session_id (str): 要删除的会话 ID。

        Returns:
            list[ReplyTarget]: 本次解除绑定的入口，供调用方清理对应的临时状态。
        """
        session = self.get(del_session_id)
        if session is None:
            raise ValueError("会话不存在或已删除。")
        if session.active_turn is not None:
            raise ValueError("该会话仍在执行或处理中断，请稍后删除。")
        if session.persisted:
            storage.delete(session.path, self.root)
        self.sessions.pop(del_session_id)
        removed = [target for target, selected in self.bindings.items() if selected == del_session_id]
        for target in removed:
            self.bindings.pop(target)
        if any(target.channel_id not in self.terminal_ids for target in removed):
            self._save_bindings(self.bindings)
        defaults = {key: sid for key, sid in self.terminal_defaults.items() if sid != del_session_id}
        if defaults != self.terminal_defaults:
            self._write_mapping(self.defaults_path, defaults)
            self.terminal_defaults = defaults
        logger.info("已删除会话：%s", del_session_id)
        return removed
