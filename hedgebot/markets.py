"""两家的市场目录、同名合约配对、手续费口径、下单精度取整。

口径来自上游 arb-bot（`crates/venues/src/hyperliquid.rs`、`crates/web/src/rh_spread/catalog.rs`、
`crates/exec/src/{hyperliquid,lighter}_broker.rs`）并用官方接口实测核对：

Hyperliquid / Entropy
- Entropy 自己的交易所 = Hyperliquid 的 HIP-3 子交易所 `io`（`perpDexs` 里 fullName = EntropyIO）。
  `/info` 请求体带 `"dex":"io"`，币名带前缀 `io:NVDA`。
- 资产编号：主 dex = meta 里的下标；HIP-3 = 100000 + perpDexs下标 × 10000 + meta下标（官方 SDK 同式）。
- 吃单费：基础档 0.045%；HIP-3 再乘 deployer 倍数（scale<1 ? 1+scale : 2×scale，io / xyz 实测 scale=1 → ×2）；
  growth mode 的合约再 ×0.1（io 绝大多数合约开着 → 0.009%）。Entropy 自返佣按它那一半份额返：×(1 − 返佣/2)，最低 0。
- 价格最多 5 位有效数字、最多 (6 − szDecimals) 位小数（整数价不受限）；数量按 szDecimals 截断；最小名义 10 美元。

Lighter（Robinhood Chain 部署）
- `GET https://api.rh.lighter.xyz/api/v1/orderBookDetails`：market_id、精度、最小下单量。吃单费真值 0（标准账户）。
- 下单的整数：数量 × 10^size_decimals，价格 × 10^price_decimals（先按 supported_* 精度取整）。
- 买单价格向下取整、卖单向上取整（保护价不会因为取整变得更差）。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

log = logging.getLogger("hedgebot.markets")

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_EXCHANGE_URL = "https://api.hyperliquid.xyz/exchange"
HL_WS_URL = "wss://api.hyperliquid.xyz/ws"
LIGHTER_BASE_URL = "https://api.rh.lighter.xyz"
LIGHTER_WS_URL = "wss://api.rh.lighter.xyz/stream"

HL_BASE_TAKER_FEE = Decimal("0.00045")
HL_MIN_NOTIONAL = Decimal("10")
MAX_ENTROPY_SELF_REBATE = Decimal("2")
SAFE_SYMBOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,23}$")   # 合约名会进文件名 / 面板：只认这些字符
LIGHTER_MAX_INT48 = (1 << 48) - 1


def D(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    return Decimal(str(value))


def fmt_decimal(value: Decimal) -> str:
    """去掉末尾 0、不用科学计数法。Hyperliquid 按解析后的数重算签名哈希，多一个 0 都会让签名对不上。"""
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


@dataclass
class HlMarket:
    dex: str                 # "" = 主 dex；"io" = Entropy；"xyz" …
    coin: str                # 接口里的原名：io:NVDA / BTC
    base: str                # 去掉前缀：NVDA
    asset_id: int
    sz_decimals: int
    max_leverage: int
    only_isolated: bool
    growth: bool
    fee_scale: Optional[Decimal]
    taker_fee: Optional[Decimal]     # 单边，小数
    mark_px: Optional[float] = None

    @property
    def venue_name(self) -> str:
        return "entropy" if self.dex == "io" else ("hyperliquid" if not self.dex else f"hyperliquid-{self.dex}")


@dataclass
class LtMarket:
    market_id: int
    symbol: str
    size_decimals: int
    price_decimals: int
    supported_size_decimals: int
    supported_price_decimals: int
    min_base: Decimal
    min_quote: Decimal
    min_imf: int             # 最低初始保证金率（万分之一）→ 最大杠杆 = 10000 / min_imf
    taker_fee: Decimal
    last_px: Optional[float] = None
    only_isolated: bool = False      # market_config.market_margin_mode == 1：这个合约只允许逐仓

    @property
    def max_leverage(self) -> int:
        return max(1, 10_000 // max(1, self.min_imf))


@dataclass
class Pair:
    symbol: str
    hl: HlMarket
    lt: LtMarket
    qty_step: Decimal
    fee_hl: Decimal
    fee_lt: Decimal

    @property
    def fee_round_trip_bp(self) -> float:
        """两家各开平一次的手续费合计（bp）。"""
        return float((self.fee_hl + self.fee_lt) * 2 * 10_000)

    def common_qty(self, order_usd: float, ref_px: float) -> Optional[Decimal]:
        """按名义算两腿共同的下单数量：向下取整到两家都能精确表示的步长；不够任一家最小下单量 = None。"""
        if ref_px <= 0 or order_usd <= 0:
            return None
        qty = (D(order_usd) / D(ref_px) / self.qty_step).to_integral_value(rounding=ROUND_DOWN) * self.qty_step
        if qty <= 0:
            return None
        notional = qty * D(ref_px)
        if qty < self.lt.min_base or notional < self.lt.min_quote or notional < HL_MIN_NOTIONAL:
            return None
        return qty

    def min_order_usd(self, ref_px: float) -> float:
        """这个合约两条腿都下得出去的最小名义（留 5% 余量）。"""
        need = max(float(self.lt.min_base) * ref_px, float(self.lt.min_quote), float(HL_MIN_NOTIONAL))
        return need * 1.05 + float(self.qty_step) * ref_px


# ---------------------------------------------------------------- Hyperliquid 取整

def hl_tick_decimals(price: Decimal, sz_decimals: int) -> int:
    """这个价位允许的小数位数：最多 5 位有效数字、最多 (6 − szDecimals) 位小数。"""
    most = max(0, 6 - sz_decimals)
    price = abs(price)
    if price >= 1:
        integer_digits = len(str(int(price)))
        significant = max(0, 5 - integer_digits)
    else:
        leading, scaled = 0, price
        while 0 < scaled < Decimal("0.1") and leading < 20:
            scaled *= 10
            leading += 1
        significant = 5 + leading
    return min(most, significant)


def hl_price(price: Any, sz_decimals: int, is_buy: bool) -> Decimal:
    """按 Hyperliquid 的 tick 规则取整：买向下、卖向上（限价不会因为取整变得更差）。"""
    px = D(price)
    if px <= 0 or not (0 <= sz_decimals <= 6):
        raise ValueError("价格或 szDecimals 不合法")
    if px == px.to_integral_value():
        return px  # 整数价不受有效数字限制
    decimals = hl_tick_decimals(px, sz_decimals)
    quantum = Decimal(1).scaleb(-decimals)
    rounded = px.quantize(quantum, rounding=ROUND_FLOOR if is_buy else ROUND_CEILING)
    if rounded <= 0:
        raise ValueError("价格取整后为 0")
    return rounded


def hl_size(qty: Any, sz_decimals: int) -> Decimal:
    return D(qty).quantize(Decimal(1).scaleb(-sz_decimals), rounding=ROUND_DOWN)


# ---------------------------------------------------------------- Lighter 取整

def lt_price_ticks(price: Any, market: LtMarket, is_buy: bool) -> Tuple[int, Decimal]:
    """返回 (sendTx 用的价格整数, 取整后的价格)。买向下、卖向上。"""
    px = D(price)
    if px <= 0:
        raise ValueError("价格必须为正")
    quantum = Decimal(1).scaleb(-market.supported_price_decimals)
    bounded = px.quantize(quantum, rounding=ROUND_FLOOR if is_buy else ROUND_CEILING)
    wire = bounded * (Decimal(10) ** market.price_decimals)
    if wire != wire.to_integral_value():
        raise ValueError("价格在链上精度下不能精确表示")
    value = int(wire)
    if not (0 < value < 2 ** 32):
        raise ValueError("价格超出 uint32 范围")
    return value, bounded


def lt_base_amount(qty: Any, market: LtMarket, exact: bool = False) -> Tuple[int, Decimal]:
    """返回 (sendTx 用的数量整数, 取整后的数量)。开仓向下取整；exact=True（只减仓）时不能有零头。"""
    q = D(qty)
    if q <= 0:
        raise ValueError("数量必须为正")
    decimals = min(market.supported_size_decimals, market.size_decimals)
    quantum = Decimal(1).scaleb(-decimals)
    rounded = q.quantize(quantum, rounding=ROUND_DOWN)
    if exact and rounded != q:
        raise ValueError("只减仓数量不能精确表示，会留下零头敞口")
    wire = rounded * (Decimal(10) ** market.size_decimals)
    value = int(wire)
    if wire != value or not (1 <= value <= LIGHTER_MAX_INT48):
        raise ValueError("数量是灰尘或超过上限")
    return value, rounded


def lt_qty_step(market: LtMarket) -> Decimal:
    return Decimal(1).scaleb(-min(market.supported_size_decimals, market.size_decimals))


# ---------------------------------------------------------------- 手续费

def hl_taker_fee(dex: str, fee_scale: Optional[Decimal], growth: bool, base_taker: Decimal,
                 entropy_self_rebate: Decimal) -> Optional[Decimal]:
    """单边吃单费率（小数）。HIP-3 合约缺 deployer 倍数 = 不知道（None），不猜。"""
    if not dex:
        return base_taker
    if fee_scale is None or fee_scale < 0:
        return None
    multiplier = (Decimal(1) + fee_scale) if fee_scale < 1 else (Decimal(2) * fee_scale)
    fee = base_taker * multiplier
    if growth:
        fee *= Decimal("0.1")
    if dex == "io" and fee_scale == 1 and entropy_self_rebate > 0:
        fee *= Decimal(1) - min(entropy_self_rebate, MAX_ENTROPY_SELF_REBATE) / 2
    return max(fee, Decimal(0))


# ---------------------------------------------------------------- 取目录

async def _post_json(session: aiohttp.ClientSession, url: str, body: Dict[str, Any]) -> Any:
    async with session.post(url, json=body, timeout=aiohttp.ClientTimeout(total=20)) as resp:
        resp.raise_for_status()
        return await resp.json(content_type=None)


async def fetch_hl_markets(session: aiohttp.ClientSession, dexes: List[str], base_taker: Decimal,
                           entropy_self_rebate: Decimal) -> Dict[str, HlMarket]:
    """base -> 市场。同一个 base 在多个 dex 上都有时，按 `dexes` 的顺序取第一个。"""
    perp_dexs = await _post_json(session, HL_INFO_URL, {"type": "perpDexs"})
    index_of = {"": 0}
    for i, row in enumerate(perp_dexs):
        if row and row.get("name"):
            index_of[row["name"]] = i
    out: Dict[str, HlMarket] = {}
    for dex in dexes:
        name = "" if dex in ("", "main") else dex
        if name not in index_of:
            raise RuntimeError(f"Hyperliquid 没有名叫 {dex!r} 的 perp dex（现有：{sorted(k or 'main' for k in index_of)}）")
        data = await _post_json(session, HL_INFO_URL, {"type": "metaAndAssetCtxs", "dex": name})
        universe, ctxs = data[0]["universe"], data[1]
        for idx, asset in enumerate(universe):  # 下标就是资产编号的一部分：不能先过滤再编号
            if asset.get("isDelisted"):
                continue
            coin = asset["name"]
            base = coin.split(":", 1)[1] if ":" in coin else coin
            if base in out:
                continue
            scale = asset.get("deployerFeeScale")
            fee_scale = Decimal(str(scale)) if scale is not None else None
            growth = asset.get("growthMode") == "enabled"
            ctx = ctxs[idx] if idx < len(ctxs) else {}
            mark = ctx.get("midPx") or ctx.get("markPx")
            asset_id = idx if not name else 100_000 + index_of[name] * 10_000 + idx
            out[base] = HlMarket(
                dex=name, coin=coin, base=base, asset_id=asset_id,
                sz_decimals=int(asset["szDecimals"]), max_leverage=int(asset.get("maxLeverage") or 1),
                only_isolated=bool(asset.get("onlyIsolated")) or asset.get("marginMode") in ("noCross", "strictIsolated"),
                growth=growth, fee_scale=fee_scale,
                taker_fee=hl_taker_fee(name, fee_scale, growth, base_taker, entropy_self_rebate),
                mark_px=float(mark) if mark else None,
            )
    return out


async def fetch_lighter_markets(session: aiohttp.ClientSession, base_url: str = LIGHTER_BASE_URL) -> Dict[str, LtMarket]:
    async with session.get(f"{base_url}/api/v1/orderBookDetails", timeout=aiohttp.ClientTimeout(total=25)) as resp:
        resp.raise_for_status()
        data = await resp.json(content_type=None)
    out: Dict[str, LtMarket] = {}
    for row in data.get("order_book_details") or []:
        if row.get("status") != "active" or row.get("market_type", "perp") != "perp":
            continue
        if row.get("is_frozen") is True:
            continue
        try:
            if Decimal(str(row.get("multiplier", "1"))) != 1 or int(row.get("quote_multiplier", 1)) != 1:
                continue  # 合约单位不是 1:1 的不做
            last = row.get("last_trade_price")
            market = LtMarket(
                market_id=int(row["market_id"]), symbol=str(row["symbol"]).upper(),
                size_decimals=int(row["size_decimals"]), price_decimals=int(row["price_decimals"]),
                supported_size_decimals=int(row["supported_size_decimals"]),
                supported_price_decimals=int(row["supported_price_decimals"]),
                min_base=Decimal(str(row["min_base_amount"])), min_quote=Decimal(str(row["min_quote_amount"])),
                min_imf=int(row.get("min_initial_margin_fraction") or 10_000),
                taker_fee=Decimal(str(row.get("taker_fee") or "0")),
                last_px=float(last) if last else None,
                only_isolated=(row.get("market_config") or {}).get("market_margin_mode") == 1,
            )
        except (KeyError, ValueError, ArithmeticError) as error:
            log.warning("Lighter 市场 %s 字段读不懂，跳过：%s", row.get("symbol"), error)
            continue
        out[market.symbol] = market
    if not out:
        raise RuntimeError("Lighter RH 没有活跃永续")
    return out


def lighter_market_blocks(details: Any, pairs: Dict[str, "Pair"],
                          oi_headroom: float = 0.03) -> Tuple[Dict[str, str], Dict[str, str]]:
    """看 Lighter 的 orderBookDetails，找出现在下单会被拒的合约（被拒 = 另一条腿成交了就是单腿）。

    返回 (不能交易, 不能开仓)：
      不能交易：合约不在列表里了 / 不是 active / 被冻结 —— 开仓平仓都别发。
      不能开仓：只允许减仓、或者总持仓量离上限不到 3% —— 新开仓会被拒，平仓不受影响。
    """
    rows = details.get("order_book_details") if isinstance(details, dict) else None
    no_trade: Dict[str, str] = {}
    no_open: Dict[str, str] = {}
    if not isinstance(rows, list):
        return no_trade, no_open
    by_id: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        try:
            by_id[int(row["market_id"])] = row
        except (KeyError, TypeError, ValueError):
            continue
    for symbol, pair in pairs.items():
        row = by_id.get(pair.lt.market_id)
        if row is None:
            no_trade[symbol] = "Lighter 的市场列表里没有这个合约了"
            continue
        if row.get("status") != "active" or row.get("is_frozen") is True:
            no_trade[symbol] = "Lighter 这个合约现在停了（不是 active 或被冻结）"
            continue
        if (row.get("market_config") or {}).get("force_reduce_only"):
            no_open[symbol] = "Lighter 这个合约现在只允许减仓，交易所不收新开仓单"
            continue
        try:
            oi = Decimal(str(row["open_interest"]))
            limit = Decimal(str(row["open_interest_limit"]))
        except (KeyError, ValueError, ArithmeticError):
            continue
        if limit > 0 and oi >= limit * Decimal(str(1 - oi_headroom)):
            no_open[symbol] = "Lighter 这个合约的总持仓量快到上限了，交易所会拒新开仓单"
    return no_trade, no_open


@dataclass
class PairingReport:
    pairs: Dict[str, Pair] = field(default_factory=dict)
    skipped: Dict[str, str] = field(default_factory=dict)


def build_pairs(hl: Dict[str, HlMarket], lt: Dict[str, LtMarket], *, symbols: List[str],
                exclude: List[str], aliases: Dict[str, str], max_identity_diff_pct: float,
                lighter_fee_override: Optional[Decimal] = None) -> PairingReport:
    """同名配对 + 价格核对（同名不等于同一资产：两边参考价差太多的不配）。

    aliases: {Entropy 那边的 base: Lighter 那边的 symbol}，只给「单位完全一样、只是名字不同」的合约用。
    """
    report = PairingReport()
    wanted = {s.upper() for s in symbols}
    excluded = {s.upper() for s in exclude}
    for base, market in sorted(hl.items()):
        lt_symbol = aliases.get(base, base).upper()
        other = lt.get(lt_symbol)
        if other is None:
            continue
        if wanted and base not in wanted:
            continue
        if not SAFE_SYMBOL.match(base):
            report.skipped[base[:24]] = "合约名里有不认识的字符"
            continue
        if base in excluded:
            report.skipped[base] = "在 exclude_symbols 里"
            continue
        if market.taker_fee is None:
            report.skipped[base] = "Entropy / Hyperliquid 这个合约的吃单费率读不到"
            continue
        if market.mark_px and other.last_px:
            diff = abs(market.mark_px - other.last_px) / ((market.mark_px + other.last_px) / 2) * 100
            if diff > max_identity_diff_pct:
                report.skipped[base] = (
                    f"两边参考价差 {diff:.2f}% > {max_identity_diff_pct}%（{market.coin}={market.mark_px} vs "
                    f"Lighter {other.symbol}={other.last_px}），多半不是同一个资产 / 单位不同"
                )
                continue
        step = max(Decimal(1).scaleb(-market.sz_decimals), lt_qty_step(other))
        fee_lt = lighter_fee_override if lighter_fee_override is not None else other.taker_fee
        report.pairs[base] = Pair(symbol=base, hl=market, lt=other, qty_step=step,
                                  fee_hl=market.taker_fee, fee_lt=fee_lt)
    for symbol in sorted(wanted - set(report.pairs) - set(report.skipped)):
        report.skipped[symbol] = "两边没有同名的活跃永续"
    return report
