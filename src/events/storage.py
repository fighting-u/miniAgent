import json
import sqlite3
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

from src.channels.base import ReplyTarget
from src.events.subscription import PriceCondition, Subscription
from src.wakeup import WakeupInput


def _encode_condition(condition: PriceCondition) -> str:
    """价格按十进制文本保存，避免浮点误差；同一条件使用固定字段顺序。"""
    return json.dumps(asdict(condition), default=str)


def _load_subscription(row: sqlite3.Row) -> Subscription:
    """还原价格订阅，通知入口与管理会话始终按创建时的值读取。"""
    data = json.loads(row["condition"])
    condition = PriceCondition(data["symbol"], data["operator"], Decimal(data["threshold"]))
    payload = WakeupInput(
        origin=ReplyTarget(row["channel_id"], row["reply_target"]),
        creator_session_id=row["creator_session_id"],
        session_mode=row["session_mode"],
        instruction=row["instruction"],
    )
    return Subscription(row["id"], payload, condition)


class SubscriptionStore:
    """在调度库中单独管理有效订阅。连接和所有操作都由 Runtime 的事件循环持有。"""

    def __init__(self, path: Path) -> None:
        """打开 SQLite 并初始化订阅表，保留上次退出前未触发的订阅。"""
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS event_subscriptions (
                id TEXT PRIMARY KEY,
                creator_session_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                reply_target TEXT NOT NULL,
                session_mode TEXT NOT NULL,
                instruction TEXT NOT NULL,
                kind TEXT NOT NULL,
                condition TEXT NOT NULL
            )
        """)

    def close(self) -> None:
        """监听停止后释放连接，保留有效订阅。"""
        self.db.close()

    def add(self, item: Subscription) -> None:
        """写入新订阅，提交成功后工具才向用户返回 ID。"""
        payload = item.payload
        with self.db:
            self.db.execute(
                """INSERT INTO event_subscriptions
                   (id, creator_session_id, channel_id, reply_target, session_mode, instruction, kind, condition)
                   VALUES (?, ?, ?, ?, ?, ?, 'price', ?)""",
                (item.id, payload.creator_session_id, payload.origin.channel_id, payload.origin.reply_target,
                 payload.session_mode, payload.instruction, _encode_condition(item.condition)),
            )

    def list_prices(self, creator_session_id: str | None = None) -> list[Subscription]:
        """监听器读取所有价格订阅，管理工具只读取创建会话名下的订阅。"""
        sql = "SELECT * FROM event_subscriptions WHERE kind = 'price'"
        if creator_session_id is None:
            rows = self.db.execute(sql)
        else:
            rows = self.db.execute(sql + " AND creator_session_id = ?", (creator_session_id,))
        return [_load_subscription(row) for row in rows]

    def get(self, creator_session_id: str, subscription_id: str) -> Subscription:
        """按 ID 定位订阅，同时核对创建会话，归属不符时不泄露其存在。"""
        row = self.db.execute(
            "SELECT * FROM event_subscriptions WHERE id = ? AND creator_session_id = ? AND kind = 'price'",
            (subscription_id, creator_session_id),
        ).fetchone()
        if row is None:
            raise ValueError("当前会话下不存在该价格订阅。")
        return _load_subscription(row)

    def update(self, item: Subscription) -> None:
        """只修改条件和指令，创建会话、通知入口和执行模式保持不变。"""
        with self.db:
            result = self.db.execute(
                """UPDATE event_subscriptions SET condition = ?, instruction = ?
                   WHERE id = ? AND creator_session_id = ? AND kind = 'price'""",
                (_encode_condition(item.condition), item.payload.instruction, item.id, item.payload.creator_session_id),
            )
            if not result.rowcount:
                raise ValueError("当前会话下不存在该价格订阅。")

    def delete_if_unchanged(self, item: Subscription) -> bool:
        """取消或命中时原子删除。查价期间被修改或取消的旧订阅不再触发。"""
        with self.db:
            result = self.db.execute(
                """DELETE FROM event_subscriptions WHERE id = ? AND creator_session_id = ?
                   AND kind = 'price' AND condition = ? AND instruction = ?""",
                (item.id, item.payload.creator_session_id, _encode_condition(item.condition), item.payload.instruction),
            )
            return result.rowcount == 1
