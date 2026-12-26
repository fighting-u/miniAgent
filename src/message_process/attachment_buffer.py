"""按输入入口暂存已下载的附件，等待用户发送正文。"""

from src.channels.base import Attachment, ReplyTarget
from src.common.attachment import MAX_FILES, MAX_TOTAL_BYTES


class AttachmentBuffer:
    """只保存本地文件引用。不同入口即使选中了同一会话，也各自累积附件。"""

    def __init__(self) -> None:
        """创建当前进程的暂存表，列表顺序与用户发送顺序一致。"""
        self._pending: dict[ReplyTarget, list[Attachment]] = {}

    def check_addition(self, origin: ReplyTarget, attachments: list[Attachment]) -> None:
        """检查本次收件和此前暂存的文件能否一起提交，不修改暂存。

        Args:
            origin (ReplyTarget): 发送附件的入口。
            attachments (list[Attachment]): 渠道已完成单文件校验的本次收件。

        Raises:
            ValueError: 合计数量或大小超限，或本地文件已无法读取。
        """
        pending = self._pending.get(origin, [])
        notice = f"本条消息未提交，仍暂存 {len(pending)} 个附件。"
        if len(pending) + len(attachments) > MAX_FILES:
            raise ValueError(f"一条消息最多携带 {MAX_FILES} 个附件。{notice}")

        # 分多次发送的文件也共用一条聊天的大小上限，按落盘后的实际大小计算。
        try:
            total_bytes = sum(item.path.stat().st_size for item in pending + attachments)
        except OSError:
            raise ValueError(f"无法读取附件大小。{notice}") from None
        if total_bytes > MAX_TOTAL_BYTES:
            raise ValueError(f"一条消息的附件合计不能超过 {MAX_TOTAL_BYTES // 1024 ** 2} MiB。{notice}")

    def stage(self, origin: ReplyTarget, attachments: list[Attachment]) -> int:
        """整批校验通过后再追加纯附件消息，失败时保留原有文件。

        Args:
            origin (ReplyTarget): 发送附件的入口。
            attachments (list[Attachment]): 本次需要等待正文的附件。

        Returns:
            int: 当前入口已暂存的附件总数。
        """
        self.check_addition(origin, attachments)
        pending = self._pending.setdefault(origin, [])
        pending.extend(attachments)
        return len(pending)

    def take(self, origin: ReplyTarget) -> list[Attachment]:
        """取出并移除该入口的整批暂存，保留磁盘上的文件。

        Args:
            origin (ReplyTarget): 接收正文或切换会话的入口。

        Returns:
            list[Attachment]: 按发送顺序排列的附件，后续收件不会修改这个列表。
        """
        return self._pending.pop(origin, [])
