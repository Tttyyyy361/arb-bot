"""信号与盈亏的纯函数（不碰网络、不碰时钟，方便单测）。

名词（单位 bp = 0.01%，分母是两家中间价的均值）：
- 开仓可成交价差 entry   = 空腿市价卖出均价 − 多腿市价买入均价（按下单数量吃盘口，已含开仓穿价）
- 平仓穿价 exit_cross    = 现在立刻平掉要付的两腿吃单损失
- 往返手续费 fees        = (Entropy 单边 + Lighter 单边) × 2
- 收敛到 0 净收益        = entry − exit_cross − fees
- 回到正常基差净收益     = 收敛到 0 净收益 ∓ 正常基差（收不回来的那部分）
      多 Lighter 空 Entropy（long_lt）：减正常基差；多 Entropy 空 Lighter（long_hl）：加正常基差
  推导：long_lt 开仓锁定 entry = 基差 − 开仓穿价；平仓时付出（平仓时的基差 + 平仓穿价）；
        基差回到正常值 N 时净利 = entry − N − 平仓穿价 − 手续费。long_hl 符号相反。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional

from .book import DIRECTIONS, LONG_LT, Quote


@dataclass
class EntryRules:
    mode: str = "auto"                  # auto | fixed
    min_net_bp: float = 1.0
    fixed_entry_bp: float = 8.0
    require_positive_spread: bool = True
    require_positive_net_to_zero: bool = False
    max_entry_bp: float = 80.0


@dataclass
class ExitRules:
    take_profit_bp: float = 0.5
    stop_loss_bp: float = 0.0
    max_hold_sec: float = 0.0
    timeout_max_loss_bp: float = 0.0


@dataclass
class EntryView:
    direction: str
    entry_bp: float
    exit_cross_bp: float
    fees_bp: float
    net_zero_bp: float
    net_normal_bp: Optional[float]
    ok: bool
    why: str            # 不开的原因；ok 时为空
    excess_bp: float    # 超过门槛多少（两个方向都够时选大的）

    def view(self) -> Dict[str, Any]:
        return {"direction": self.direction, "entry_bp": round(self.entry_bp, 3),
                "exit_cross_bp": round(self.exit_cross_bp, 3), "fees_bp": round(self.fees_bp, 3),
                "net_zero_bp": round(self.net_zero_bp, 3),
                "net_normal_bp": None if self.net_normal_bp is None else round(self.net_normal_bp, 3),
                "ok": self.ok, "why": self.why}


def entry_view(quote: Quote, direction: str, fees_bp: float, normal_bp: Optional[float],
               rules: EntryRules) -> EntryView:
    entry = quote.entry_bp(direction)
    exit_cross = quote.exit_cross_bp(direction)
    net_zero = entry - exit_cross - fees_bp
    net_normal: Optional[float] = None
    if normal_bp is not None:
        net_normal = net_zero - normal_bp if direction == LONG_LT else net_zero + normal_bp

    why = ""
    excess = float("-inf")
    if entry > rules.max_entry_bp:
        why = f"价差 {entry:.1f}bp 超过上限 {rules.max_entry_bp:g}bp（多半是一边盘口冻住 / 熔断）"
    elif rules.mode == "fixed":
        excess = entry - rules.fixed_entry_bp
        if excess < 0:
            why = f"开仓价差 {entry:.2f}bp < 固定门槛 {rules.fixed_entry_bp:g}bp"
    else:
        if net_normal is None:
            why = "正常基差还没攒够"
        else:
            excess = net_normal - rules.min_net_bp
            if excess < 0:
                why = f"回到正常净收益 {net_normal:.2f}bp < 门槛 {rules.min_net_bp:g}bp"
            elif rules.require_positive_spread and entry <= 0:
                why = f"开仓可成交价差 {entry:.2f}bp 不为正"
            elif rules.require_positive_net_to_zero and net_zero <= 0:
                why = f"收敛到 0 净收益 {net_zero:.2f}bp 不为正"
    return EntryView(direction=direction, entry_bp=entry, exit_cross_bp=exit_cross, fees_bp=fees_bp,
                     net_zero_bp=net_zero, net_normal_bp=net_normal, ok=not why, why=why, excess_bp=excess)


def entry_views(quote: Quote, fees_bp: float, normal_bp: Optional[float], rules: EntryRules) -> List[EntryView]:
    return [entry_view(quote, d, fees_bp, normal_bp, rules) for d in DIRECTIONS]


def pick_entry(views: List[EntryView]) -> Optional[EntryView]:
    """满足条件的方向里，超过门槛最多的那个。"""
    good = [v for v in views if v.ok]
    return max(good, key=lambda v: v.excess_bp) if good else None


# ---------------------------------------------------------------- 仓位

@dataclass
class Position:
    id: str
    symbol: str
    direction: str
    qty_hl: Decimal
    qty_lt: Decimal
    hl_px: float                 # Entropy 腿实际开仓均价
    lt_px: float                 # Lighter 腿实际开仓均价
    open_fee_usd: float
    opened_at: float             # Unix 秒
    mode: str = "paper"
    signal_entry_bp: float = 0.0      # 发现价差（信号那一刻按盘口算的可成交价差）
    fill_entry_bp: float = 0.0        # 实际成交价差
    normal_bp: Optional[float] = None
    net_normal_bp: Optional[float] = None
    fee_estimated: bool = True
    adopted: bool = False             # 启动时从交易所实仓接管的（没有信号记录）
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def notional(self) -> float:
        return (self.hl_px * float(self.qty_hl) + self.lt_px * float(self.qty_lt)) / 2.0

    @property
    def max_qty(self) -> float:
        return float(max(self.qty_hl, self.qty_lt))

    def to_json(self) -> Dict[str, Any]:
        return {"id": self.id, "symbol": self.symbol, "direction": self.direction,
                "qty_hl": str(self.qty_hl), "qty_lt": str(self.qty_lt), "hl_px": self.hl_px, "lt_px": self.lt_px,
                "open_fee_usd": self.open_fee_usd, "opened_at": self.opened_at, "mode": self.mode,
                "signal_entry_bp": self.signal_entry_bp, "fill_entry_bp": self.fill_entry_bp,
                "normal_bp": self.normal_bp, "net_normal_bp": self.net_normal_bp,
                "fee_estimated": self.fee_estimated, "adopted": self.adopted, "extra": self.extra}

    @classmethod
    def from_json(cls, raw: Dict[str, Any]) -> "Position":
        direction = raw["direction"]
        if direction not in DIRECTIONS:
            raise ValueError(f"不认识的方向 {direction!r}")
        return cls(id=str(raw["id"]), symbol=str(raw["symbol"]), direction=direction,
                   qty_hl=Decimal(str(raw["qty_hl"])), qty_lt=Decimal(str(raw["qty_lt"])),
                   hl_px=float(raw["hl_px"]), lt_px=float(raw["lt_px"]),
                   open_fee_usd=float(raw.get("open_fee_usd") or 0.0), opened_at=float(raw["opened_at"]),
                   mode=str(raw.get("mode") or "paper"),
                   signal_entry_bp=float(raw.get("signal_entry_bp") or 0.0),
                   fill_entry_bp=float(raw.get("fill_entry_bp") or 0.0),
                   normal_bp=raw.get("normal_bp"), net_normal_bp=raw.get("net_normal_bp"),
                   fee_estimated=bool(raw.get("fee_estimated", True)), adopted=bool(raw.get("adopted", False)),
                   extra=dict(raw.get("extra") or {}))


def fill_entry_bp(direction: str, hl_px: float, lt_px: float) -> float:
    """按两条腿的实际成交均价算的开仓价差（空腿成交价 − 多腿成交价）。"""
    ref = (hl_px + lt_px) / 2.0
    if ref <= 0:
        return 0.0
    diff = (hl_px - lt_px) if direction == LONG_LT else (lt_px - hl_px)
    return diff / ref * 1e4


def gross_usd(direction: str, qty_hl: float, qty_lt: float, hl_open: float, lt_open: float,
              hl_close: float, lt_close: float) -> float:
    """两条腿的价差盈亏（不含手续费），按各自实际数量折算。"""
    if direction == LONG_LT:      # Entropy 空、Lighter 多
        return (hl_open - hl_close) * qty_hl + (lt_close - lt_open) * qty_lt
    return (hl_close - hl_open) * qty_hl + (lt_open - lt_close) * qty_lt


@dataclass
class Mark:
    """按现在的盘口立刻平仓，整笔算下来是多少。"""
    hl_close: float
    lt_close: float
    gross_usd: float
    close_fee_usd: float
    net_usd: float
    net_bp: float

    def view(self) -> Dict[str, Any]:
        return {"hl_close": self.hl_close, "lt_close": self.lt_close, "gross_usd": round(self.gross_usd, 5),
                "close_fee_usd": round(self.close_fee_usd, 5), "net_usd": round(self.net_usd, 5),
                "net_bp": round(self.net_bp, 3)}


def mark_position(position: Position, quote: Quote, fee_hl: float, fee_lt: float) -> Mark:
    """quote 必须是按这笔仓位的数量算的（`make_quote(..., position.max_qty)`）。"""
    hl_close, lt_close = quote.close_prices(position.direction)
    qty_hl, qty_lt = float(position.qty_hl), float(position.qty_lt)
    gross = gross_usd(position.direction, qty_hl, qty_lt, position.hl_px, position.lt_px, hl_close, lt_close)
    close_fee = fee_hl * hl_close * qty_hl + fee_lt * lt_close * qty_lt
    net = gross - position.open_fee_usd - close_fee
    notional = position.notional
    return Mark(hl_close=hl_close, lt_close=lt_close, gross_usd=gross, close_fee_usd=close_fee,
                net_usd=net, net_bp=(net / notional * 1e4) if notional > 0 else 0.0)


def exit_reason(net_bp: float, held_sec: float, rules: ExitRules) -> Optional[str]:
    if net_bp >= rules.take_profit_bp:
        return "take_profit"
    if rules.stop_loss_bp > 0 and net_bp <= -rules.stop_loss_bp:
        return "stop_loss"
    if rules.max_hold_sec > 0 and held_sec >= rules.max_hold_sec and net_bp >= -rules.timeout_max_loss_bp:
        return "timeout"
    return None
