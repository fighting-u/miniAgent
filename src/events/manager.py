import asyncio
import logging
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from uuid6 import uuid7

from src.channels.base import Submit
from src.events.monitors.price import PriceMonitor
from src.events.storage import SubscriptionStore
from src.events.subscription import PriceCondition, PriceOperator, Subscription
from src.wakeup import WakeupInput, build_wakeup_message

# 记录订阅生命周期和触发结果，不记录委托正文和通知地址。
logger = logging.getLogger(__name__)


class EventManager:
    """管理一次性订阅。监听器报告命中后，统一向 Runtime 提交主动请求。"""

    def __init__(self, submit: Submit, db_path: Path, poll_interval: int) -> None:
        """保存进程内回调和配置，等渠道就绪后再打开订阅库。"""
        self.submit = submit
        self.db_path = db_path
        self.poll_interval = poll_interval
        self._store: SubscriptionStore | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def store(self) -> SubscriptionStore:
        """启动前和关闭期间拒绝管理请求，避免误报订阅成功或误删创建会话。"""
        if self._store is None:
            raise ValueError("事件订阅暂不可用，请稍后再试。")
        return self._store

    def start(self) -> None:
        """所有会话共用一个价格监听器，每轮直接读取尚未触发的订阅。"""
        self._store = SubscriptionStore(self.db_path)
        monitor = PriceMonitor(self.poll_interval, self.store.list_prices, self.on_match)
        self._task = asyncio.create_task(monitor.run(), name="price-monitor")
        logger.info("价格监听已启动，轮询间隔 %s 秒", self.poll_interval)

    async def stop(self) -> None:
        """停止查价并等待协程退出，已提交的请求由 Runtime 收尾。"""
        if self._task is None:
            return
        store = self.store
        self._store = None
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None
            store.close()
            logger.info("价格监听已停止")

    def list_subscriptions(self, creator_session_id: str) -> list[Subscription]:
        """按创建会话查询，工具和删除会话前的检查共用。"""
        return self.store.list_prices(creator_session_id)

    def create(self, payload: WakeupInput, condition: PriceCondition) -> Subscription:
        """持久化一次性订阅，下一轮查价开始使用。"""
        item = Subscription(str(uuid7()), payload, condition)
        self.store.add(item)
        logger.info("已创建价格订阅：id=%s", item.id)
        return item

    def update(
        self, creator_session_id: str, subscription_id: str, *, symbol: str | None = None,
        operator: PriceOperator | None = None, threshold: Decimal | None = None, instruction: str | None = None,
    ) -> Subscription:
        """合并用户显式修改的字段，保留创建入口、会话和未修改的规则。"""
        item = self.store.get(creator_session_id, subscription_id)
        rule = item.condition
        updated = Subscription(
            item.id,
            replace(item.payload, instruction=instruction if instruction is not None else item.payload.instruction),
            PriceCondition(
                symbol=symbol if symbol is not None else rule.symbol,
                operator=operator if operator is not None else rule.operator,
                threshold=threshold if threshold is not None else rule.threshold,
            ),
        )
        self.store.update(updated)
        logger.info("已更新价格订阅：id=%s", item.id)
        return updated

    def cancel(self, creator_session_id: str, subscription_id: str) -> None:
        """取消仍在等待条件满足的订阅。"""
        item = self.store.get(creator_session_id, subscription_id)
        if not self.store.delete_if_unchanged(item):
            raise ValueError("订阅已变更，请重新查询。")
        logger.info("已取消价格订阅：id=%s", item.id)

    def on_match(self, item: Subscription, event_context: str) -> None:
        """先原子删除本轮命中的订阅，再提交一次，不等待模型执行或渠道送达。"""
        message = build_wakeup_message(item.payload, event_context)
        if not self.store.delete_if_unchanged(item):
            logger.info("忽略查价期间已修改或取消的订阅：id=%s", item.id)
            return
        self.submit(message)
        logger.info("事件已触发：id=%s request=%s", item.id, message.request_id)
