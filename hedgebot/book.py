"""本地盘口 + 按数量吃单的报价。

公式照搬上游 arb-bot `crates/web/src/rh_spread/book.rs`：
- 可成交价差 = 空腿市价卖出均价 − 多腿市价买入均价（按下单数量逐档吃盘口，深度不够 = None，不把滑点当 0）
- 平仓穿价   = 两条腿相对各自中间价的吃单损失
盘口里的量都是「标的数量」（不是美元名义）。价格用 float 做信号计算（bp 级够用），
真正下单的价格 / 数量在 markets.py 里用 Decimal 精确取整。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple


class LocalBook:
    """一个市场的本地盘口：价格 -> 数量。"""

    __slots__ = ("bids", "asks", "recv_ns", "source_ms", "lag_ms", "nonce", "_bid_keys", "_ask_keys", "top_only")

    def __init__(self) -> None:
        self.bids: Dict[float, float] = {}
        self.asks: Dict[float, float] = {}
        self.recv_ns: int = 0          # 本机收到最近一条行情的时刻（monotonic_ns）
        self.source_ms: Optional[int] = None  # 交易所自带时间戳（毫秒），没有为 None
        self.lag_ms: Optional[float] = None   # 最近一条：本机收到时刻 − 交易所时间戳（含本机时钟偏差）
        self.nonce: Optional[int] = None      # Lighter 增量连续性
        self._bid_keys: Optional[List[float]] = None   # 降序缓存
        self._ask_keys: Optional[List[float]] = None   # 升序缓存
        self.top_only: bool = False    # 只有顶档（Hyperliquid bbo）

    # ---- 写 ----
    def clear(self) -> None:
        self.bids.clear()
        self.asks.clear()
        self._bid_keys = None
        self._ask_keys = None
        self.nonce = None

    def replace(self, bids: Iterable[Tuple[float, float]], asks: Iterable[Tuple[float, float]]) -> None:
        """整本替换（快照）。"""
        self.bids = {p: s for p, s in bids if p > 0 and s > 0}
        self.asks = {p: s for p, s in asks if p > 0 and s > 0}
        self._bid_keys = None
        self._ask_keys = None

    def apply(self, bids: Iterable[Tuple[float, float]], asks: Iterable[Tuple[float, float]]) -> None:
        """增量：数量 <= 0 删档，同价后写覆盖。"""
        for p, s in bids:
            if p <= 0:
                continue
            if s <= 0:
                if self.bids.pop(p, None) is not None:
                    self._bid_keys = None
            else:
                if p not in self.bids:
                    self._bid_keys = None
                self.bids[p] = s
        for p, s in asks:
            if p <= 0:
                continue
            if s <= 0:
                if self.asks.pop(p, None) is not None:
                    self._ask_keys = None
            else:
                if p not in self.asks:
                    self._ask_keys = None
                self.asks[p] = s

    def set_top(self, bid: Optional[Tuple[float, float]], ask: Optional[Tuple[float, float]]) -> None:
        """只有顶档的盘口（Hyperliquid bbo）：整体替换，旧顶档不能冒充第二档。"""
        self.bids = {bid[0]: bid[1]} if bid and bid[0] > 0 and bid[1] > 0 else {}
        self.asks = {ask[0]: ask[1]} if ask and ask[0] > 0 and ask[1] > 0 else {}
        self._bid_keys = None
        self._ask_keys = None
        self.top_only = True

    # ---- 读 ----
    def _bids_sorted(self) -> List[float]:
        if self._bid_keys is None:
            self._bid_keys = sorted(self.bids, reverse=True)
        return self._bid_keys

    def _asks_sorted(self) -> List[float]:
        if self._ask_keys is None:
            self._ask_keys = sorted(self.asks)
        return self._ask_keys

    def best_bid(self) -> Optional[float]:
        keys = self._bids_sorted()
        return keys[0] if keys else None

    def best_ask(self) -> Optional[float]:
        keys = self._asks_sorted()
        return keys[0] if keys else None

    def top(self) -> Optional[Tuple[float, float]]:
        """两边都有且不交叉（买一 < 卖一）才是能用的盘口。"""
        bid, ask = self.best_bid(), self.best_ask()
        if bid is None or ask is None or bid >= ask:
            return None
        return bid, ask

    def mid(self) -> Optional[float]:
        t = self.top()
        return (t[0] + t[1]) / 2.0 if t else None

    def top_sizes(self) -> Optional[Tuple[float, float]]:
        t = self.top()
        if not t:
            return None
        return self.bids[t[0]], self.asks[t[1]]

    def buy_avg(self, qty: float) -> Optional[float]:
        """市价买 qty 个的均价（吃卖盘）。深度不够 = None。"""
        return _walk(self._asks_sorted(), self.asks, qty)

    def sell_avg(self, qty: float) -> Optional[float]:
        """市价卖 qty 个的均价（吃买盘）。深度不够 = None。"""
        return _walk(self._bids_sorted(), self.bids, qty)

    def buy_worst(self, qty: float) -> Optional[float]:
        """买 qty 个要吃到的最差一档价格。"""
        return _worst(self._asks_sorted(), self.asks, qty)

    def sell_worst(self, qty: float) -> Optional[float]:
        return _worst(self._bids_sorted(), self.bids, qty)


def _walk(keys: List[float], side: Dict[float, float], qty: float) -> Optional[float]:
    if qty <= 0:
        return None
    left, cost = qty, 0.0
    for price in keys:
        size = side[price]
        take = left if left < size else size
        cost += take * price
        left -= take
        if left <= 1e-12:
            return cost / qty
    return None


def _worst(keys: List[float], side: Dict[float, float], qty: float) -> Optional[float]:
    if qty <= 0:
        return None
    left = qty
    for price in keys:
        left -= side[price]
        if left <= 1e-12:
            return price
    return None


# 方向命名（全项目统一）：
#   LONG_LT = 多 Lighter、空 Entropy —— Entropy 价格偏高时开
#   LONG_HL = 多 Entropy、空 Lighter —— Lighter 价格偏高时开
LONG_LT = "long_lt"
LONG_HL = "long_hl"
DIRECTIONS = (LONG_LT, LONG_HL)


@dataclass
class Quote:
    """某一时刻、按给定数量算出的四个吃单均价和派生指标。单位：bp = 0.01%。"""

    qty: float
    ref: float           # 两家中间价的均值
    hl_mid: float
    lt_mid: float
    hl_buy: float        # 在 Entropy 市价买 qty 的均价
    hl_sell: float
    lt_buy: float
    lt_sell: float
    basis_bp: float      # (Entropy 中间价 − Lighter 中间价) / ref

    def entry_bp(self, direction: str) -> float:
        """开仓可成交价差：空腿卖出均价 − 多腿买入均价。已含开仓穿价。"""
        if direction == LONG_LT:
            return (self.hl_sell - self.lt_buy) / self.ref * 1e4
        return (self.lt_sell - self.hl_buy) / self.ref * 1e4

    def exit_cross_bp(self, direction: str) -> float:
        """这个方向的仓位「立即平仓」要付的穿价（两腿相对各自中间价的吃单损失）。"""
        if direction == LONG_LT:   # 平仓 = 卖 Lighter、买回 Entropy
            return ((self.lt_mid - self.lt_sell) + (self.hl_buy - self.hl_mid)) / self.ref * 1e4
        return ((self.hl_mid - self.hl_sell) + (self.lt_buy - self.lt_mid)) / self.ref * 1e4

    def close_prices(self, direction: str) -> Tuple[float, float]:
        """平掉这个方向的仓位，现在两腿的可成交均价：(Entropy 腿, Lighter 腿)。"""
        if direction == LONG_LT:   # Entropy 腿是空 -> 买回；Lighter 腿是多 -> 卖出
            return self.hl_buy, self.lt_sell
        return self.hl_sell, self.lt_buy

    def open_prices(self, direction: str) -> Tuple[float, float]:
        """开这个方向，现在两腿的可成交均价：(Entropy 腿, Lighter 腿)。"""
        if direction == LONG_LT:
            return self.hl_sell, self.lt_buy
        return self.hl_buy, self.lt_sell


def make_quote(hl: LocalBook, lt: LocalBook, qty: float) -> Optional[Quote]:
    """任一边盘口不可用、或深度不够 qty，返回 None。"""
    hl_mid, lt_mid = hl.mid(), lt.mid()
    if hl_mid is None or lt_mid is None or qty <= 0:
        return None
    ref = (hl_mid + lt_mid) / 2.0
    if ref <= 0:
        return None
    hl_buy, hl_sell = hl.buy_avg(qty), hl.sell_avg(qty)
    lt_buy, lt_sell = lt.buy_avg(qty), lt.sell_avg(qty)
    if hl_buy is None or hl_sell is None or lt_buy is None or lt_sell is None:
        return None
    return Quote(
        qty=qty, ref=ref, hl_mid=hl_mid, lt_mid=lt_mid,
        hl_buy=hl_buy, hl_sell=hl_sell, lt_buy=lt_buy, lt_sell=lt_sell,
        basis_bp=(hl_mid - lt_mid) / ref * 1e4,
    )


def mid_basis_bp(hl: LocalBook, lt: LocalBook) -> Optional[float]:
    a, b = hl.mid(), lt.mid()
    if a is None or b is None:
        return None
    ref = (a + b) / 2.0
    return (a - b) / ref * 1e4 if ref > 0 else None
