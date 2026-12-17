"""新浪财经的证券联想与批量行情。对外统一使用可直接查询报价的代码。"""

import logging
import re
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from enum import Enum
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

# 只记录解析失败的数量，不记录搜索词和行情原文。
logger = logging.getLogger(__name__)


class Market(str, Enum):
    """按交易时段、报价格式和计价单位划分市场。"""

    CN = "沪深北"
    HK = "港股"
    US = "美股"
    CN_GOLD = "国内黄金（元/克）"
    LONDON_GOLD = "伦敦金（美元/盎司）"


@dataclass(frozen=True)
class Security:
    """证券候选项，symbol 已包含查询所需的市场前缀。"""

    symbol: str
    name: str


@dataclass(frozen=True)
class Quote:
    """本次采样的价格与行情时间，时间包含时区。"""

    symbol: str
    price: Decimal
    timestamp: datetime


# 黄金没有统一的证券联想结果，固定支持这两个现货品种。
_CN_GOLD = Security("gds_AU9999", "国内黄金（上金所 Au99.99）")
_LONDON_GOLD = Security("hf_XAU", "伦敦金（现货黄金 XAUUSD）")
# 新浪原始日期时间按北京时间返回，美股正常交易时段另有美东时间字段。
_BEIJING = ZoneInfo("Asia/Shanghai")
# 各交易地的常规监听窗口使用当地时间，纽约夏令时由时区数据库处理。
_HONG_KONG = ZoneInfo("Asia/Hong_Kong")
_NEW_YORK = ZoneInfo("America/New_York")
# 美股盘中时间固定用英文月份，避免依赖进程的语言环境。
_US_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def market_for(symbol: str) -> Market:
    """校验完整的新浪行情代码，禁止把裸数字、场外基金代码或多标的拼接串当成单个标的。"""
    if re.fullmatch(r"(?:sh|sz|bj)[0-9]{6}", symbol):
        return Market.CN
    if re.fullmatch(r"rt_hk[0-9]{5}", symbol):
        return Market.HK
    if re.fullmatch(r"gb_[a-z][a-z0-9]{0,9}(?:\$[a-z])?", symbol):
        return Market.US
    if symbol == _CN_GOLD.symbol:
        return Market.CN_GOLD
    if symbol == _LONDON_GOLD.symbol:
        return Market.LONDON_GOLD
    raise ValueError("不支持该行情代码，请先用 search_security 查询。")


def is_market_open(market: Market, now: datetime) -> bool:
    """按带时区的时间判断常规监听窗口。首版按工作日过滤，不维护节假日历。"""
    if market in (Market.US, Market.LONDON_GOLD):
        local = now.astimezone(_NEW_YORK)
    elif market == Market.HK:
        local = now.astimezone(_HONG_KONG)
    else:
        local = now.astimezone(_BEIJING)
    day, clock = local.weekday(), local.time()

    if market == Market.LONDON_GOLD:
        # 新浪伦敦金报价窗口对应纽约周日 17:15 至周五 16:55。
        return day < 4 or (day == 4 and clock <= time(16, 55)) or (day == 6 and clock >= time(17, 15))
    if market == Market.CN_GOLD:
        # 夜盘跨日，周五晚延续至周六凌晨，周一凌晨没有上一场夜盘。
        if clock <= time(2, 30):
            return 1 <= day <= 5
        return day < 5 and (time(9) <= clock <= time(11, 30) or time(13, 30) <= clock <= time(15, 30) or clock >= time(20))
    if day >= 5:
        return False
    if market == Market.US:
        return time(9, 30) <= clock <= time(16)
    if market == Market.HK:
        return time(9, 30) <= clock <= time(12) or time(13) <= clock <= time(16)
    return time(9, 30) <= clock <= time(11, 30) or time(13) <= clock <= time(15)


async def _request(url: str) -> str:
    """两个接口均返回 GBK 文本。网络错误交给调用方按工具请求或后台采样分别处理。"""
    async with httpx.AsyncClient(headers={"Referer": "https://finance.sina.com.cn/"}) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.content.decode("gbk", errors="replace")


async def search_security(keyword: str) -> list[Security]:
    """按名称、简称或代码检索，去除同一标的的重复项及不支持的品种。"""
    key = keyword.strip().lower()
    if not key:
        raise ValueError("请输入证券名称或代码。")

    if key in ("国内金价", "国内黄金", "沪金99", "au9999", "au99.99", "gds_au9999"):
        return [_CN_GOLD]
    if key in ("伦敦金", "伦敦金现", "伦敦金现货", "xau", "xauusd", "hf_xau"):
        return [_LONDON_GOLD]

    # 联想接口不使用港美股报价前缀。美股类别股的联想代码用点，报价代码用美元符号。
    query = key.removeprefix("rt_hk").removeprefix("gb_").replace("$", ".")
    body = await _request(f"https://suggest3.sinajs.cn/suggest/type=&key={quote(query, safe='')}&name=suggest")
    results: dict[str, Security] = {}
    if key in ("黄金", "金价", "现货黄金"):
        results = {item.symbol: item for item in (_CN_GOLD, _LONDON_GOLD)}

    # 原文为 var suggest="候选1;候选2"，只读取数据部分。
    for row in body.partition('"')[2].partition('"')[0].split(";"):
        fields = row.split(",")
        if len(fields) < 5:
            continue
        kind, symbol, name = fields[1], fields[3].lower(), fields[4].strip()
        if not name or not name.isprintable():
            continue
        if kind == "31":
            symbol = "rt_hk" + symbol
        elif kind == "41":
            symbol = "gb_" + symbol.replace(".", "$")
        try:
            market_for(symbol)
        except ValueError:
            continue  # 联想结果同时含场外基金、期货等品种。
        item = Security(symbol, name)
        if symbol == key:
            return [item]
        results[symbol] = item
    return list(results.values())


def _us_timestamp(fields: list[str]) -> datetime:
    """美股 fields[3] 也随盘前盘后行情更新，fields[25] 才对应 fields[1] 的盘中价格。"""
    updated = datetime.fromisoformat(fields[3]).replace(tzinfo=_BEIJING).astimezone(_NEW_YORK)
    # 示例 Dec 16 04:00PM EST。日期缺少年份，使用同一次更新的美东日期校验，拒绝前一日收盘价。
    month, day, clock, _ = fields[25].split()
    if _US_MONTHS[updated.month - 1] != month or int(day) != updated.day:
        raise ValueError("美股正常交易时段报价已过期")
    hour, minute = map(int, clock[:-2].split(":"))
    if not 1 <= hour <= 12 or clock[-2:] not in ("AM", "PM"):
        raise ValueError("无效的美股行情时间")
    return updated.replace(hour=hour % 12 + (12 if clock.endswith("PM") else 0), minute=minute, second=0)


def _parse_quote(symbol: str, fields: list[str]) -> Quote:
    """按市场提取最新价和对应时间。港股日期用斜杠，黄金的日期和时间顺序相反。"""
    market = market_for(symbol)
    if market == Market.US:
        price = Decimal(fields[1])
        timestamp = _us_timestamp(fields)
    else:
        if market == Market.CN:
            price = Decimal(fields[3])
            date, time = fields[30], fields[31]
        elif market == Market.HK:
            price = Decimal(fields[6])
            date, time = fields[17].replace("/", "-"), fields[18]
        else:
            price = Decimal(fields[0])
            date, time = fields[12], fields[6]
        timestamp = datetime.fromisoformat(f"{date} {time}").replace(tzinfo=_BEIJING)

    if not price.is_finite() or price <= 0:
        raise ValueError("无效行情价格")
    return Quote(symbol, price, timestamp)


async def get_quotes(symbols: set[str]) -> dict[str, Quote]:
    """批量查询最新价，忽略未返回、停牌无报价或字段无效的标的，保留其余可用报价。"""
    if not symbols:
        return {}
    for symbol in symbols:
        market_for(symbol)
    body = await _request("https://hq.sinajs.cn/list=" + ",".join(sorted(symbols)))

    quotes: dict[str, Quote] = {}
    for symbol, data in re.findall(r'var hq_str_([\w$]+)="([^"]*)"', body):
        if symbol not in symbols or not data:
            continue
        try:
            quotes[symbol] = _parse_quote(symbol, data.split(","))
        except (InvalidOperation, ValueError, IndexError, OverflowError):
            continue  # 单条格式异常时继续处理同批的其他标的。

    if len(quotes) < len(symbols):
        logger.warning("行情缺失或无效：请求 %d 条，有效 %d 条", len(symbols), len(quotes))
    return quotes
