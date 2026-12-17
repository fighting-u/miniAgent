from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from src.wakeup import WakeupInput

# 工具、存储和价格监听器共用严格比较，等于阈值时不触发。
PriceOperator = Literal["lt", "gt"]


@dataclass(frozen=True)
class PriceCondition:
    """价格条件只保存行情代码和比较规则，市场由行情代码确定。"""

    symbol: str
    operator: PriceOperator
    threshold: Decimal

    def matches(self, price: Decimal) -> bool:
        """按订阅指定的方向比较十进制价格。"""
        return price < self.threshold if self.operator == "lt" else price > self.threshold

    def __str__(self) -> str:
        """让工具展示和命中通知使用同一条条件。"""
        return f"{self.symbol} {'<' if self.operator == 'lt' else '>'} {self.threshold}"


@dataclass(frozen=True)
class Subscription:
    """一次性订阅的不可变快照，查价期间发生的修改不会改变本轮条件。"""

    id: str
    payload: WakeupInput
    condition: PriceCondition
