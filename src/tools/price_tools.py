import logging
from decimal import Decimal, InvalidOperation
from typing import Literal

import httpx

from src.events.manager import EventManager
from src.events.monitors.market import market_for, search_security
from src.events.subscription import PriceCondition, PriceOperator, Subscription
from src.tools.tool import ToolContext, ToolResult, text_result
from src.wakeup import SessionMode, WakeupInput

# 只记录工具校验和查询失败原因，不输出搜索词和委托正文。
logger = logging.getLogger(__name__)


async def run_search_security(keyword: str) -> ToolResult:
    """返回候选名称、市场和可直接用于 price_alert 的完整行情代码。"""
    if not isinstance(keyword, str) or not keyword.strip():
        return text_result("请提供证券名称或代码。", is_error=True)
    try:
        items = await search_security(keyword)
    except httpx.HTTPError as error:
        logger.warning("证券搜索请求失败：%s", type(error).__name__)
        return text_result("证券搜索暂时失败，请稍后重试。", is_error=True)
    if not items:
        return text_result("未找到支持的标的，请尝试更完整的名称或代码。")
    return text_result("\n".join(f"{item.symbol}  {item.name}（{market_for(item.symbol).value}）" for item in items))


def _parse_threshold(value: str | float) -> Decimal:
    """按十进制解析报价阈值，拒绝零、负数、无穷和非数字。"""
    try:
        threshold = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("threshold 必须为正数。") from error
    if not threshold.is_finite() or threshold <= 0:
        raise ValueError("threshold 必须为正数。")
    return threshold


def _describe(item: Subscription) -> str:
    """展示订阅 ID、价格条件及触发时将执行的委托。"""
    target = item.payload.creator_session_id if item.payload.session_mode == "current" else "新会话"
    return (
        f"订阅 ID：{item.id}\n一次性条件：{item.condition}\n"
        f"执行会话：{target}\n指令：{item.payload.instruction}"
    )


async def run_price_alert(
    action: Literal["create", "list", "update", "cancel"],
    *,
    manager: EventManager,
    context: ToolContext,
    subscription_id: str | None = None,
    symbol: str | None = None,
    operator: PriceOperator | None = None,
    threshold: str | float | None = None,
    instruction: str | None = None,
    session_mode: SessionMode | None = None,
) -> ToolResult:
    """在 Runtime 事件循环内管理本轮会话的订阅，入口和归属只读取 ToolContext。"""
    session_id = context.session_id
    try:
        if action not in ("create", "list", "update", "cancel"):
            raise ValueError("未知的价格订阅操作。")
        if action in ("create", "list") and subscription_id is not None:
            raise ValueError("创建和列出订阅不需要 subscription_id。")
        if session_mode is not None and (action != "create" or session_mode not in ("current", "new")):
            raise ValueError("仅创建时可选择 current 或 new。")

        has_changes = any(value is not None for value in (symbol, operator, threshold, instruction))
        if action in ("list", "cancel") and has_changes:
            raise ValueError("仅创建和修改时可提供价格条件或指令。")
        if action == "list":
            items = manager.list_subscriptions(session_id)
            return text_result("\n\n".join(map(_describe, items)) or "当前会话暂无价格订阅。")

        if symbol is not None:
            if not isinstance(symbol, str):
                raise ValueError("symbol 必须为行情代码。")
            symbol = symbol.strip()
            market_for(symbol)
        if operator is not None and operator not in ("lt", "gt"):
            raise ValueError("operator 只支持 lt（低于）和 gt（高于）。")
        price = _parse_threshold(threshold) if threshold is not None else None
        if instruction is not None:
            if not isinstance(instruction, str) or not instruction.strip():
                raise ValueError("触发指令不能为空。")
            instruction = instruction.strip()

        if action == "create":
            if symbol is None or operator is None or price is None or instruction is None:
                raise ValueError("创建订阅需要 symbol、operator、threshold 和 instruction。")
            payload = WakeupInput(context.origin, session_id, session_mode or "current", instruction)
            item = manager.create(payload, PriceCondition(symbol, operator, price))
            return text_result(_describe(item))

        if not isinstance(subscription_id, str) or not subscription_id.strip():
            raise ValueError("请提供要操作的 subscription_id。")
        if action == "cancel":
            manager.cancel(session_id, subscription_id)
            return text_result(f"已取消价格订阅 {subscription_id}。")
        if not has_changes:
            raise ValueError("请提供要修改的条件或指令。")
        item = manager.update(
            session_id, subscription_id, symbol=symbol, operator=operator, threshold=price, instruction=instruction,
        )
        return text_result(_describe(item))
    except ValueError as error:
        logger.warning("价格订阅操作失败：%s", error)
        return text_result(str(error), is_error=True)
