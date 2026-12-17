import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable

import httpx

from src.events.monitors.market import get_quotes, is_market_open, market_for
from src.events.subscription import Subscription

# 监听器只记录轮询故障和被跳过的行情，不输出响应正文。
logger = logging.getLogger(__name__)
# 部分行情只精确到分钟，允许两分钟内的报价，避免休市旧价触发一次性订阅。
MAX_QUOTE_AGE = timedelta(minutes=2)


class PriceMonitor:
    """按市场过滤并批量查询价格，只有条件满足时才报告命中。"""

    def __init__(
        self, interval: int, list_subscriptions: Callable[[], list[Subscription]],
        on_match: Callable[[Subscription, str], None],
    ) -> None:
        """由 EventManager 注入采样间隔、订阅读取和命中回调。"""
        self.interval = interval
        self.list_subscriptions = list_subscriptions
        self.on_match = on_match

    async def run(self) -> None:
        """串行完成每轮检查，网络故障保留订阅，等下一个间隔再查。"""
        while True:
            try:
                await self.check_prices()
            except httpx.HTTPError as error:
                logger.warning("行情请求失败，下轮重试：%s", type(error).__name__)
            except Exception:
                # 后台任务没有上层请求接收异常，避免一次故障让后续所有订阅停止监听。
                logger.exception("价格监听本轮检查失败")
            await asyncio.sleep(self.interval)

    async def check_prices(self) -> None:
        """同一标的只请求一次，按各自条件独立判断，向 Agent 提交触发时的行情快照。"""
        by_symbol: dict[str, list[Subscription]] = {}
        for item in self.list_subscriptions():
            by_symbol.setdefault(item.condition.symbol, []).append(item)

        now = datetime.now(timezone.utc)
        active = {symbol for symbol in by_symbol if is_market_open(market_for(symbol), now)}
        if not active:
            return

        quotes = await get_quotes(active)
        received = datetime.now(timezone.utc)
        for quote in quotes.values():
            market = market_for(quote.symbol)
            age = received - quote.timestamp
            if not timedelta(0) <= age <= MAX_QUOTE_AGE or not is_market_open(market, quote.timestamp):
                logger.debug("跳过陈旧或非交易时段的行情：symbol=%s time=%s", quote.symbol, quote.timestamp)
                continue

            for item in by_symbol[quote.symbol]:
                if not item.condition.matches(quote.price):
                    continue
                self.on_match(
                    item,
                    f"市场：{market.value}，触发条件：{item.condition}，采样价格：{quote.price}，"
                    f"行情时间：{quote.timestamp.isoformat(timespec='seconds')}。",
                )
