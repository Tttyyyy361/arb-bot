"""下单层的公共类型 + 纸面券商。

所有腿都是**带限价保护的 IOC**（吃单、不挂单）：买单限价 = 盘口吃到的最差一档 × (1 + 滑点上限)，卖单反之。
限价只是「最差能接受的价格」，成交价是盘口实际吃到的价格，两者不是一回事。

一条腿的结局分五种，只有前四种是交易所明确告诉我们的：
  filled    全部成交
  partial   成交了一部分，剩下的被 IOC 撤掉
  unfilled  一点没成交（没有对手盘 / 限价内吃不到）
  rejected  交易所拒单（保证金不够、参数不对、限频……），没有进撮合
  unknown   结果不明（超时、5xx、应答读不懂）—— 可能成交了也可能没有；**绝不**据此重发或反向单
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Any, Callable, Dict, List, Optional

from .book import LocalBook
from .markets import Pair, hl_size, lt_qty_step

FILLED = "filled"
PARTIAL = "partial"
UNFILLED = "unfilled"
REJECTED = "rejected"
UNKNOWN = "unknown"

HL = "hl"   # Entropy（Hyperliquid HIP-3 dex io）
LT = "lt"   # Lighter（Robinhood Chain）
VENUE_NAMES = {HL: "Entropy", LT: "Lighter"}


@dataclass
class LegResult:
    venue: str
    status: str
    is_buy: bool
    req_qty: Decimal
    filled_qty: Decimal = Decimal(0)
    avg_px: Optional[float] = None
    fee_usd: Optional[float] = None       # None = 交易所还没给，先按费率估
    limit_px: Optional[Decimal] = None
    reduce_only: bool = False
    order_id: str = ""
    detail: str = ""
    send_ms: float = 0.0                  # 调用 → 请求写出
    done_ms: float = 0.0                  # 调用 → 拿到结局
    sent_wall_ms: int = 0                 # 请求发出的墙上时刻（查成交明细用）

    @property
    def definitive(self) -> bool:
        return self.status != UNKNOWN

    @property
    def notional(self) -> float:
        return float(self.filled_qty) * (self.avg_px or 0.0)

    def view(self) -> Dict[str, Any]:
        return {"venue": self.venue, "status": self.status, "side": "buy" if self.is_buy else "sell",
                "req_qty": str(self.req_qty), "filled_qty": str(self.filled_qty), "avg_px": self.avg_px,
                "fee_usd": self.fee_usd, "limit_px": str(self.limit_px) if self.limit_px is not None else None,
                "reduce_only": self.reduce_only, "order_id": self.order_id, "detail": self.detail,
                "send_ms": round(self.send_ms, 2), "done_ms": round(self.done_ms, 1)}


@dataclass
class VenuePosition:
    qty: Decimal                 # 带符号：正 = 多，负 = 空
    entry_px: float
    info: Dict[str, Any] = field(default_factory=dict)


class BrokerError(RuntimeError):
    pass


class Broker:
    """接口。实盘实现见 hl_broker.py / lighter_broker.py。"""

    venue: str = ""
    live: bool = False

    async def start(self) -> None:  # 连接、校验凭据；失败抛 BrokerError
        return None

    async def stop(self) -> None:
        return None

    async def prepare(self, pair: Pair, leverage: int) -> None:
        """把这个合约设成配置的保证金模式 + 杠杆并读回确认。失败抛 BrokerError（这次不开仓）。"""
        return None

    async def place_ioc(self, pair: Pair, is_buy: bool, qty: Decimal, limit_px: Decimal,
                        reduce_only: bool) -> LegResult:
        raise NotImplementedError

    async def positions(self) -> Dict[str, VenuePosition]:
        """这家交易所上现在的真实持仓：合约名 -> 持仓（只含配对里的合约）。"""
        return {}

    async def balance(self) -> Dict[str, Any]:
        return {}

    async def actual_fees(self, legs: List[LegResult]) -> None:
        """尽量把这些腿的手续费换成交易所实际扣的（查不到就保持 None，由调用方按费率估）。"""
        return None

    def health(self) -> Dict[str, Any]:
        return {}

    def why_not_ready(self) -> str:
        """现在发单会不会被耽搁或被拒（nonce 没准备好、限频额度不够……）。能发返回空串。只看本地的数，不发请求。"""
        return ""

    def headroom(self) -> Optional[int]:
        """限频额度还剩几个请求。None = 不限。"""
        return None

    async def freshen(self) -> None:
        """一单做完之后的收尾（比如把 nonce 重读好），别拖到下一单发出之前。"""
        return None

    def hint_elapsed(self, ms: float) -> None:
        """（只有纸面用）上一条腿从发出到有结果花了多久。实盘什么都不做。"""
        return None


PAPER_REAL_RTT_MS = 25.0      # 实盘里 Entropy 下单往返的实测量级（16～34ms）


class PaperBroker(Broker):
    """纸面：拿真实盘口模拟 IOC。等一段模拟延迟后，按**那一刻**的盘口在限价内逐档吃，吃到多少算多少。

    Entropy 的盘口只有顶档一档：数量超过顶档的部分看不见，纸面里按「没吃到」算（偏保守）。
    """

    def __init__(self, venue: str, book_of: Callable[[Pair], Optional[LocalBook]], latency_ms: float,
                 fee_of: Callable[[Pair], float]):
        self.venue = venue
        self.live = False
        self._book_of = book_of
        self._latency = max(0.0, latency_ms) / 1000.0
        self._fee_of = fee_of
        self._pos: Dict[str, VenuePosition] = {}
        self._seq = 0
        self._head_start = 0.0

    def hint_elapsed(self, ms: float) -> None:
        """「先 Entropy 后 Lighter」时，纸面里第一条腿等了一整段模拟延迟才有结果，实盘只要一个往返（约 25ms）。

        多等的那一段从这条腿的模拟延迟里扣掉，不然纸面会把第二条腿算得比实盘慢。
        """
        self._head_start = max(0.0, ms - PAPER_REAL_RTT_MS) / 1000.0

    def _step(self, pair: Pair) -> Decimal:
        return Decimal(1).scaleb(-pair.hl.sz_decimals) if self.venue == HL else lt_qty_step(pair.lt)

    async def place_ioc(self, pair: Pair, is_buy: bool, qty: Decimal, limit_px: Decimal,
                        reduce_only: bool) -> LegResult:
        started = time.perf_counter()
        self._seq += 1
        result = LegResult(venue=self.venue, status=UNFILLED, is_buy=is_buy, req_qty=qty, limit_px=limit_px,
                           reduce_only=reduce_only, order_id=f"paper-{self.venue}-{self._seq}",
                           sent_wall_ms=int(time.time() * 1000))
        delay, self._head_start = max(0.0, self._latency - self._head_start), 0.0
        if delay:
            await asyncio.sleep(delay)
        want = qty
        held = self._pos.get(pair.symbol)
        if reduce_only:
            closable = Decimal(0)
            if held is not None and ((held.qty > 0) != is_buy):
                closable = abs(held.qty)
            want = min(want, closable)
            if want <= 0:
                result.status = REJECTED
                result.detail = "只减仓：这个方向没有可平的仓位"
                result.done_ms = (time.perf_counter() - started) * 1000
                return result
        book = self._book_of(pair)
        if book is None or book.top() is None:
            result.detail = "盘口不可用"
            result.done_ms = (time.perf_counter() - started) * 1000
            return result
        side = book.asks if is_buy else book.bids
        prices = sorted(side) if is_buy else sorted(side, reverse=True)
        limit = float(limit_px)
        left = float(want)
        cost = 0.0
        for price in prices:
            if (is_buy and price > limit) or ((not is_buy) and price < limit):
                break
            take = min(left, side[price])
            cost += take * price
            left -= take
            if left <= 1e-12:
                break
        step = self._step(pair)
        filled = (Decimal(repr(float(want) - max(left, 0.0))) / step).to_integral_value(rounding=ROUND_DOWN) * step
        if filled <= 0:
            result.detail = "限价内没有对手盘"
            result.done_ms = (time.perf_counter() - started) * 1000
            return result
        raw_filled = float(want) - max(left, 0.0)
        result.avg_px = cost / raw_filled
        result.filled_qty = filled
        result.status = FILLED if filled >= want else PARTIAL
        if result.status == PARTIAL:
            result.detail = "限价内 / 可见深度只够一部分"
        result.fee_usd = self._fee_of(pair) * float(filled) * result.avg_px
        self._apply(pair.symbol, filled if is_buy else -filled, result.avg_px)
        result.done_ms = (time.perf_counter() - started) * 1000
        return result

    def _apply(self, symbol: str, delta: Decimal, price: float) -> None:
        held = self._pos.get(symbol)
        if held is None or held.qty == 0:
            self._pos[symbol] = VenuePosition(qty=delta, entry_px=price)
            return
        new_qty = held.qty + delta
        if new_qty == 0:
            self._pos.pop(symbol, None)
        elif (held.qty > 0) == (delta > 0):   # 同向加仓：均价按数量加权
            held.entry_px = (held.entry_px * float(abs(held.qty)) + price * float(abs(delta))) / float(abs(new_qty))
            held.qty = new_qty
        elif (new_qty > 0) == (held.qty > 0):  # 减仓：均价不变
            held.qty = new_qty
        else:                                  # 反手
            self._pos[symbol] = VenuePosition(qty=new_qty, entry_px=price)

    def reset(self) -> None:
        self._pos.clear()

    def seed(self, symbol: str, qty: Decimal, entry_px: float) -> None:
        """重启时把上次没平的纸面仓位放回来。"""
        if qty != 0:
            self._pos[symbol] = VenuePosition(qty=qty, entry_px=entry_px)

    async def positions(self) -> Dict[str, VenuePosition]:
        return dict(self._pos)

    async def balance(self) -> Dict[str, Any]:
        return {"paper": True}

    def health(self) -> Dict[str, Any]:
        return {"mode": "paper", "latency_ms": self._latency * 1000}


def round_open_qty(pair: Pair, qty: Decimal) -> Decimal:
    """开仓数量：向下取到两家都能精确表示的步长。"""
    return (qty / pair.qty_step).to_integral_value(rounding=ROUND_DOWN) * pair.qty_step


def venue_qty(pair: Pair, venue: str, qty: Decimal) -> Decimal:
    """按某一家自己的步长向下取整（补腿 / 平仓用）。"""
    if venue == HL:
        return hl_size(qty, pair.hl.sz_decimals)
    step = lt_qty_step(pair.lt)
    return (qty / step).to_integral_value(rounding=ROUND_DOWN) * step


def venue_min_ok(pair: Pair, venue: str, qty: Decimal, px: float) -> bool:
    """这个数量在这一家下得出去吗（最小下单量 / 最小名义）。只减仓的单交易所通常不卡最小额，这里只用于补腿。"""
    if qty <= 0:
        return False
    notional = float(qty) * px
    if venue == HL:
        return notional >= 10.0
    return qty >= pair.lt.min_base and notional >= float(pair.lt.min_quote)
