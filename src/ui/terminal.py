import argparse
import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from src.ui.terminal_ui import TerminalUI
from src.config import Config, DEFAULT_CONFIG_PATH
from src.channels.base import InboundType, OutboundType


class TerminalClient:
    """通过 WebSocket 对话，仅持有会话标识和本地界面。"""

    def __init__(self, url: str, ui: TerminalUI | None = None) -> None:
        """允许测试注入界面；正常启动时等待服务端返回模型信息后创建。"""
        self.url = url
        self.ui = ui
        self.session_id = ""
        self.connection: Any = None
        self.pending: dict[str, asyncio.Queue[dict[str, Any]]] = {}  # 仅收集需要等待的查询和切换结果。
        self.approvals: set[str] = set()  # 按会话区分审批，只有输入循环读取键盘。

    async def request(self, text: str = "", request_type: InboundType = InboundType.CHAT,
                      session_id: str | None = None) -> list[dict[str, Any]]:
        """等待菜单查询和会话切换。普通聊天发出即返回，首次创建只等到取得会话 ID。"""
        request_id = uuid4().hex
        selected = self.session_id if session_id is None else session_id
        command = text.split(maxsplit=1)[0] if text else ""
        wait = request_type != InboundType.CHAT or command in {"/new", "/resume", "/delete"} or not selected
        if wait:
            self.pending[request_id] = asyncio.Queue()
        try:
            await self.connection.send(json.dumps({
                "request_id": request_id, "session_id": selected, "type": request_type, "input": text,
            }, ensure_ascii=False))
            events = []
            while wait:
                event = await self.pending[request_id].get()
                events.append(event)
                if event["type"] in (OutboundType.DONE, OutboundType.SESSION_CREATED):
                    break
            return events
        finally:
            self.pending.pop(request_id, None)

    async def _receive(self) -> None:
        """唯一的 WebSocket 读取者。主动事件也即时展示，不占用键盘输入。

        Returns:
            None: 持续处理连接上的展示事件，同时唤醒等待查询结果的请求。
        """
        while True:
            event = json.loads(await self.connection.recv())
            request_id = event.get("request_id", "")
            kind = event["type"]
            session_id = event["session_id"]
            if request_id and kind == OutboundType.SESSION_CREATED:
                # 首次创建只保存 ID；输入已在本地展示，不清屏或重复回显。
                self.session_id = session_id
            elif request_id and kind in (OutboundType.SESSION, OutboundType.SESSION_HISTORY):
                self.session_id = session_id
                if self.ui is None:
                    self.ui = TerminalUI(event.get("model", ""), event.get("workdir"))
                self.ui.show_session(event["items"], event["title"])
            elif kind == OutboundType.ITEMS:
                self.ui.show_items(event["items"])
            elif kind == OutboundType.ATTACHMENT:
                attachment = event["attachment"]
                print(f"[附件] {attachment['name']}  {attachment['path']}")
            elif kind == OutboundType.REQUEST_APPROVAL:
                self.approvals.add(session_id)
                print(f"[审批 · 会话 {session_id}] {event['text']}")
            elif kind in (OutboundType.ERROR, OutboundType.STATUS, OutboundType.USAGE_SUMMARY):
                print(event["text"])
            elif kind == OutboundType.QUEUE_RETURNED:
                print("已中断当前任务。以下排队消息已清空，如需继续请重新发送：")
                print("\n".join(event["messages"]))
            if request_id in self.pending:
                self.pending[request_id].put_nowait(event)

    async def _read_commands(self) -> None:
        """聊天、审批和菜单串行读取输入，模型运行时仍可发出控制命令。"""
        await self.request(request_type=InboundType.GET_HISTORY)
        while True:
            try:
                text = (await self.ui.read_input()).strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not text:
                continue
            if text == "/q":
                break
            if text in {"/resume", "/delete"}:
                events = await self.request(request_type=InboundType.LIST_SESSIONS)
                entries = next((event["sessions"] for event in events if event["type"] == OutboundType.SESSIONS), [])
                selected = await self.ui.choose_session(entries, action="删除" if text == "/delete" else "恢复")
                if selected is None:
                    continue
                if text == "/resume":
                    await self.request(request_type=InboundType.GET_HISTORY, session_id=selected)
                    continue
                if text == "/delete":
                    info = next(entry for entry in entries if entry["id"] == selected)
                    if not await self.ui.confirm_delete(info, selected == self.session_id):
                        print("已取消删除。")
                        continue
                text = f"{text} {selected}" + (" confirm" if text == "/delete" else "")
            if text in {"yes", "no"} and self.session_id in self.approvals:
                approval_session = self.session_id
                self.approvals.remove(approval_session)
                await self.request(text, session_id=approval_session)
                continue
            if text == "/stop":
                self.approvals.discard(self.session_id)
            await self.request(text)

    async def run(self) -> None:
        """收包和输入同时运行，任一退出时收回另一任务。"""
        # 本机连接不走环境代理；退出客户端只关闭连接，不取消常驻端任务。
        async with connect(self.url, proxy=None, max_size=None) as connection:
            self.connection = connection
            tasks = [asyncio.create_task(self._receive()), asyncio.create_task(self._read_commands())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        print("终端已断开，常驻程序继续运行。")


def main() -> None:
    """解析终端连接地址，运行独立聊天客户端。"""
    parser = argparse.ArgumentParser(description="MiniAgent 终端客户端")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="统一配置文件路径")
    parser.add_argument("--url", help="覆盖配置中的常驻端 WebSocket 地址")
    args = parser.parse_args()
    try:
        config = Config.load(args.config)
        asyncio.run(TerminalClient(args.url or config.terminal_url).run())
    except (OSError, ConnectionClosed) as error:
        print(f"无法继续连接常驻程序：{error}")
    except KeyboardInterrupt:
        print("终端已断开，常驻程序继续运行。")


if __name__ == "__main__":
    main()
