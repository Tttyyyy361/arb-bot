"""对冲引擎：行情 → 同步样本 → 信号 → 双腿并发下单 → 持仓 → 平仓。

同步与「防假同步」
------------------
1. 只有两家**最新一条行情的到达时间差 <= sync_ms**（默认 5ms）的那一刻才算同步样本，只在同步样本上判断开 / 平。
2. Entropy（Hyperliquid）的 bbo 推送**到我们手里时已经是约 0.2 秒前的盘口**（消息自带交易所时间戳，实测到达时刻
   比它晚 P50 约 230ms；Lighter 约 10ms）。也就是说到达时间对得再齐，比的也是「Entropy 0.2 秒前」和「Lighter 现在」。
   行情一动，Lighter 先到、Entropy 后到，中间这 0.2 秒会凭空多出一个价差 —— 追进去，Entropy 那条腿一定成交在更差的价格。
   所以信号必须同时在两个口径上成立：
     a) 现在的口径：Entropy 最新盘口 vs Lighter 现在的盘口；
     b) 对齐口径：Entropy 最新盘口 vs Lighter 在「Entropy 这份盘口对应的那个时刻」的盘口（按交易所时间戳回看）。
   只在 a 成立、b 不成立的，记为「滞后假信号」，不下单（面板与日志里有计数）。平仓同理。
   `strategy.lag_guard: false` 可以关掉这一条（只按 a 下单；开仓的假信号照样计数，方便对比）。

执行
----
- 两条腿同时发（asyncio.gather），都是带限价保护的 IOC；限价 = 信号那一刻盘口吃到的最差一档 ± 滑点上限。
  信号 → 发单之间不做任何额外的查询 / 确认。
- 一条腿成交、另一条没成交（交易所明确回了「没成交 / 只成交一部分」）：按**现在的盘口**对缺的那条腿补发，最多
  retry_missing_leg 次。结果不明（超时 / 5xx）绝不补发。
- 补不上：`on_single_leg: hold`（默认）= 锁住这个合约、报出两边的真实持仓，等人处理，其它合约照常；
  `unwind` = 把多出来的那条腿只减仓平掉。
- 正常路径不做下单后的验仓；只有异常（单腿 / 结果不明）和启动时才读一次两家的真实持仓。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Deque, Dict, List, Optional, Tuple

from .baseline import Baseline
from .book import LONG_HL, LONG_LT, LocalBook, Quote, make_quote, mid_basis_bp
from .brokers import (FILLED, HL, LT, PARTIAL, UNFILLED, VENUE_NAMES, Broker, BrokerError, LegResult,
                      VenuePosition, venue_min_ok, venue_qty)
from .config import Config
from .feeds import HyperliquidFeed, LighterFeed
from .markets import D, Pair
from .store import Store
from .strategy import (EntryRules, EntryView, ExitRules, Mark, Position, entry_view, entry_views, exit_reason,
                       fill_entry_bp, mark_position, pick_entry)

log = logging.getLogger("hedgebot.engine")

BEIJING = timezone(timedelta(hours=8))
DIRECTION_TEXT = {LONG_LT: "多 Lighter / 空 Entropy", LONG_HL: "多 Entropy / 空 Lighter"}
TAPE_LEVELS = 6


def beijing(ts: float) -> str:
    return datetime.fromtimestamp(ts, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def us_session(ts: float) -> str:
    """美股时段（纽约时间，不含节假日）：rth 盘中 / pre 盘前 / post 盘后 / overnight 夜盘 / weekend 周末。"""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.fromtimestamp(ts, ZoneInfo("America/New_York"))
    except Exception:  # noqa: BLE001 —— 系统没有时区库：不拦
        return "rth"
    minutes = now.hour * 60 + now.minute
    day = now.weekday()  # 0 = 周一
    if day == 5 or (day == 6 and minutes < 20 * 60) or (day == 4 and minutes >= 20 * 60):
        return "weekend"
    if day == 6:
        return "overnight"
    if 9 * 60 + 30 <= minutes < 16 * 60:
        return "rth"
    if 4 * 60 <= minutes < 9 * 60 + 30:
        return "pre"
    if 16 * 60 <= minutes < 20 * 60:
        return "post"
    return "overnight"


class LagEstimator:
    """Entropy 行情推送延迟（本机收到时刻 − 交易所时间戳）的滚动分位数。"""

    def __init__(self, default_ms: float = 250.0, size: int = 400):
        self._values: Deque[float] = deque(maxlen=size)
        self.p50 = default_ms
        self.p90 = default_ms * 1.3
        self._since = 0

    def add(self, lag_ms: Optional[float]) -> None:
        if lag_ms is None or not (0.0 < lag_ms < 10_000.0):
            return
        self._values.append(lag_ms)
        self._since += 1
        if self._since >= 20 or len(self._values) <= 20:
            self._since = 0
            ordered = sorted(self._values)
            self.p50 = ordered[len(ordered) // 2]
            self.p90 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]

    @property
    def count(self) -> int:
        return len(self._values)


@dataclass
class Sym:
    pair: Pair
    position: Optional[Position] = None
    busy: bool = False
    lock: str = ""
    lock_until: float = 0.0            # 0 = 一直锁到人工解锁
    cooldown_until: float = 0.0
    prepared: bool = False
    hold: Dict[str, float] = field(default_factory=dict)
    tape: Deque[Tuple[float, list, list]] = field(default_factory=deque)   # (交易所毫秒, bids, asks)
    n_hl: int = 0
    n_lt: int = 0
    n_sync: int = 0
    n_raw: int = 0          # 同步样本里按现在的口径过了门槛
    n_phantom: int = 0      # 其中按对齐口径不成立（滞后假信号）
    n_noalign: int = 0      # 其中对齐口径没法核对（回看记录不够）
    n_fire: int = 0
    last_sample_at: float = 0.0
    last_sync_at: float = 0.0
    last: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OpenPlan:
    direction: str
    qty: Decimal
    hl_buy: bool
    lt_buy: bool
    hl_limit: Decimal
    lt_limit: Decimal
    view: EntryView
    aligned: Optional[EntryView]
    normal_bp: Optional[float]
    skew_ms: float
    signal_ns: int
    quote: Quote


@dataclass
class ClosePlan:
    reason: str
    hl_buy: bool
    lt_buy: bool
    hl_limit: Decimal
    lt_limit: Decimal
    mark: Optional[Mark]
    skew_ms: float
    signal_ns: int


class Engine:
    def __init__(self, cfg: Config, pairs: Dict[str, Pair], hl_broker: Broker, lt_broker: Broker, store: Store):
        self.cfg = cfg
        self.pairs = pairs
        self.hl = hl_broker
        self.lt = lt_broker
        self.brokers = {HL: hl_broker, LT: lt_broker}
        self.store = store
        self.syms: Dict[str, Sym] = {s: Sym(pair=p) for s, p in pairs.items()}
        self.by_coin = {p.hl.coin: s for s, p in pairs.items()}
        self.by_market = {str(p.lt.market_id): s for s, p in pairs.items()}
        self.hl_feed = HyperliquidFeed([p.hl.coin for p in pairs.values()], self.on_update)
        self.lt_feed = LighterFeed([p.lt.market_id for p in pairs.values()], self.on_update)
        entry = cfg.strategy.entry
        self.baseline = Baseline(entry.baseline_window_sec, entry.baseline_min_sec)
        self.lag = LagEstimator()
        self.sync_ns = int(cfg.strategy.sync_ms * 1e6)
        self.started_at = time.time()
        self.paused = ""                   # 非空 = 不开新仓（已有仓位照常管）
        self.consecutive_failures = 0
        self.daily = {"date": "", "net_usd": 0.0, "cycles": 0}
        self.totals = {"cycles": 0, "net_usd": 0.0, "gross_usd": 0.0, "fee_usd": 0.0, "wins": 0,
                       "volume_entropy_usd": 0.0, "volume_lighter_usd": 0.0, "abnormal": 0, "misses": 0}
        self.recent: Deque[Dict[str, Any]] = deque(maxlen=60)       # 最近的周期
        self.alerts: Deque[Dict[str, Any]] = deque(maxlen=60)       # 最近的异常
        self.balances: Dict[str, Any] = {}
        self._lt_connects = 0
        self.settle_scale = 1.0            # 异常后读回持仓前的等待倍数（测试里设成 0）
        self._stop = asyncio.Event()
        self._tasks: List[asyncio.Task] = []
        self._jobs: set = set()
        self._seq = 0

    # ================================================================ 规则
    def _entry_rules(self, symbol: str) -> EntryRules:
        s = self.cfg.strategy
        e = s.entry
        return EntryRules(mode=e.mode, min_net_bp=s.for_symbol(symbol, "min_net_bp", e.min_net_bp),
                          fixed_entry_bp=s.for_symbol(symbol, "fixed_entry_bp", e.fixed_entry_bp),
                          require_positive_spread=e.require_positive_spread,
                          require_positive_net_to_zero=e.require_positive_net_to_zero,
                          max_entry_bp=e.max_entry_bp)

    def _exit_rules(self, symbol: str) -> ExitRules:
        s = self.cfg.strategy
        x = s.exit
        return ExitRules(take_profit_bp=s.for_symbol(symbol, "take_profit_bp", x.take_profit_bp),
                         stop_loss_bp=x.stop_loss_bp, max_hold_sec=x.max_hold_sec,
                         timeout_max_loss_bp=x.timeout_max_loss_bp)

    def _order_usd(self, symbol: str) -> float:
        return self.cfg.strategy.for_symbol(symbol, "order_usd", self.cfg.strategy.order_usd)

    def opening_blocked(self, now: float) -> str:
        """现在不能开新仓的原因；能开返回空串。"""
        if self.paused:
            return self.paused
        if self.store.paused_by_file():
            return "data/PAUSE 文件存在"
        limit = self.cfg.strategy.max_daily_loss_usd
        if limit > 0 and self.daily["net_usd"] <= -limit:
            return f"今天（UTC）已实现亏损 {self.daily['net_usd']:.2f} 美元，达到上限 {limit:g}"
        session = us_session(now)
        if session not in self.cfg.strategy.trade_sessions:
            return f"现在是美股 {session} 时段，不在 trade_sessions 里"
        held = sum(1 for s in self.syms.values() if s.position is not None or s.busy)
        if held >= self.cfg.strategy.max_open:
            return f"已有 {held} 笔持仓 / 在途，达到 max_open"
        short = self._margin_short()
        if short:
            return short
        return ""

    def _margin_short(self) -> str:
        """实盘：按最近一次读到的余额，哪一家的可用保证金连一笔都不够（读不到余额时不拦）。"""
        if not self.cfg.live or not self.balances or "error" in self.balances:
            return ""
        need = self.cfg.strategy.order_usd / max(1, self.cfg.strategy.leverage) * 1.2
        entropy = self.balances.get("entropy") or {}
        available: Optional[float] = None
        if "usdc_available" in entropy:                      # 统一账户 / 组合保证金
            available = float(entropy["usdc_available"])
        elif entropy.get("account_mode") == "disabled":      # 标准账户：每个 dex 的保证金分开
            dexes = [v for k, v in entropy.items() if k.startswith("dex_") and isinstance(v, dict)]
            if dexes:
                available = min(float(d.get("withdrawable") or 0) for d in dexes)
        # 其它模式（如 dexAbstraction，交易所会自动从主账户划保证金）不拦：算不准就不猜
        if available is not None and available < need:
            return f"Entropy 可用保证金 {available:.2f} 不够开一笔（要约 {need:.2f}）"
        lighter = self.balances.get("lighter") or {}
        if "available_balance" in lighter and float(lighter["available_balance"]) < need:
            return f"Lighter 可用保证金 {float(lighter['available_balance']):.2f} 不够开一笔（要约 {need:.2f}）"
        return ""

    # ================================================================ 行情回调
    def on_update(self, venue: str, key: str) -> None:
        symbol = self.by_coin.get(key) if venue == HL else self.by_market.get(key)
        if symbol is None:
            return
        sym = self.syms[symbol]
        pair = sym.pair
        hl_book = self.hl_feed.book(pair.hl.coin)
        lt_book = self.lt_feed.book(pair.lt.market_id)
        if venue == HL:
            sym.n_hl += 1
            if hl_book is not None:
                self.lag.add(hl_book.lag_ms)
        else:
            sym.n_lt += 1
            if self._lt_connects != self.lt_feed.stats.connects:      # Lighter 重连过：旧的回看记录全部作废
                self._lt_connects = self.lt_feed.stats.connects
                for other in self.syms.values():
                    other.tape.clear()
            if lt_book is not None:
                self._record_tape(sym, lt_book)
        if hl_book is None or lt_book is None:
            return
        skew_ns = abs(hl_book.recv_ns - lt_book.recv_ns)
        if skew_ns > self.sync_ns:
            return
        try:
            self._on_synced(sym, hl_book, lt_book, skew_ns / 1e6, max(hl_book.recv_ns, lt_book.recv_ns))
        except Exception:  # noqa: BLE001 —— 评估里任何异常都不能把行情任务带崩
            log.exception("%s 评估信号时出错", symbol)

    @staticmethod
    def _record_tape(sym: Sym, book: LocalBook) -> None:
        ts = float(book.source_ms) if book.source_ms else time.time() * 1000 - 10.0
        bid_keys = book._bids_sorted()[:TAPE_LEVELS]
        ask_keys = book._asks_sorted()[:TAPE_LEVELS]
        tape = sym.tape
        if tape and ts < tape[-1][0]:
            ts = tape[-1][0]
        tape.append((ts, [(p, book.bids[p]) for p in bid_keys], [(p, book.asks[p]) for p in ask_keys]))
        cutoff = ts - 3000.0
        while len(tape) >= 2 and tape[1][0] <= cutoff:     # 留住 cutoff 之前的最后一条：cutoff 之后任意时刻的盘口都查得到
            tape.popleft()

    @staticmethod
    def _lt_book_at(sym: Sym, ts_ms: float) -> Optional[LocalBook]:
        """Lighter 在交易所时间 ts_ms 那一刻的盘口（顶部几档）。回看不到那么早 = None。"""
        tape = sym.tape
        if not tape or tape[0][0] > ts_ms:
            return None
        chosen = None
        for row in reversed(tape):
            if row[0] <= ts_ms:
                chosen = row
                break
        if chosen is None:
            return None
        book = LocalBook()
        book.replace(chosen[1], chosen[2])
        return book

    def _aligned_time_ms(self, hl_book: LocalBook, now_ms: float) -> float:
        """Entropy 这份盘口「确知有效」的最晚时刻（交易所时间）。

        刚到的那条：它自己的时间戳。已经安静了一阵：现在 − 推送延迟 P90（这之前要是变过，推送早该到了）。
        """
        known_until = now_ms - self.lag.p90
        if hl_book.source_ms:
            return max(float(hl_book.source_ms), known_until)
        return known_until

    @staticmethod
    def _limit(book: LocalBook, is_buy: bool, qty: float, slip_bp: float) -> Optional[Decimal]:
        worst = book.buy_worst(qty) if is_buy else book.sell_worst(qty)
        if worst is None:
            worst = book.best_ask() if is_buy else book.best_bid()
        if worst is None:
            return None
        return D(worst * (1 + slip_bp / 1e4) if is_buy else worst * (1 - slip_bp / 1e4))

    # ================================================================ 同步样本
    def _on_synced(self, sym: Sym, hl_book: LocalBook, lt_book: LocalBook, skew_ms: float, signal_ns: int) -> None:
        now = time.time()
        pair = sym.pair
        symbol = pair.symbol
        sym.n_sync += 1
        sym.last_sync_at = now
        hl_mid, lt_mid = hl_book.mid(), lt_book.mid()
        if hl_mid is None or lt_mid is None:
            return
        ref = (hl_mid + lt_mid) / 2.0
        normal = self.baseline.normal(symbol, now)
        normal_bp = normal.median if normal else None
        qty = pair.common_qty(self._order_usd(symbol), ref)
        quote = make_quote(hl_book, lt_book, float(qty)) if qty is not None else None
        rules = self._entry_rules(symbol)
        fees_bp = pair.fee_round_trip_bp
        views = entry_views(quote, fees_bp, normal_bp, rules) if quote else []

        aligned_book: Optional[LocalBook] = None
        aligned_quote: Optional[Quote] = None
        if quote is not None:
            aligned_book = self._lt_book_at(sym, self._aligned_time_ms(hl_book, now * 1000))
            if aligned_book is not None:
                aligned_quote = make_quote(hl_book, aligned_book, float(qty))

        sym.last = {
            "ts": now, "skew_ms": round(skew_ms, 2), "hl_bid": hl_book.best_bid(), "hl_ask": hl_book.best_ask(),
            "lt_bid": lt_book.best_bid(), "lt_ask": lt_book.best_ask(),
            "basis_bp": round((hl_mid - lt_mid) / ref * 1e4, 3), "normal_bp": normal_bp,
            "qty": str(qty) if qty is not None else None,
            "views": [v.view() for v in views],
            "note": "" if quote else ("金额不够最小下单量" if qty is None else "盘口深度不够这笔金额"),
        }
        self._maybe_sample(sym, hl_book, lt_book, quote, aligned_quote, normal_bp, fees_bp, skew_ms, now)

        if sym.busy:
            return
        if sym.position is not None:
            self._check_exit(sym, hl_book, lt_book, aligned_book, skew_ms, signal_ns, now)
            return
        if quote is None or qty is None:
            sym.hold.clear()
            return
        best = pick_entry(views)
        if best is None:
            sym.hold.clear()
            return
        sym.n_raw += 1
        guard = self.cfg.strategy.lag_guard
        aligned_view: Optional[EntryView] = None
        if aligned_quote is None:
            # Lighter 的回看记录还够不到那个时刻（刚启动 / 刚重连）：没法核对，这次不下单
            sym.n_noalign += 1
            if guard:
                sym.hold.clear()
                return
        else:
            aligned_view = entry_view(aligned_quote, best.direction, fees_bp, normal_bp, rules)
            if not aligned_view.ok:
                sym.n_phantom += 1
                sym.last["phantom"] = now
                if guard:
                    sym.hold.clear()
                    return
        if sym.lock or now < sym.cooldown_until or self.opening_blocked(now):
            sym.hold.clear()
            return
        mono = time.monotonic()
        started = sym.hold.get(best.direction)
        if started is None:
            sym.hold = {best.direction: mono}
            started = mono
        if (mono - started) * 1000.0 < self.cfg.strategy.entry.hold_ms:
            return
        slip = self.cfg.execution.ioc_slippage_bp
        hl_buy = best.direction == LONG_HL
        lt_buy = best.direction == LONG_LT
        hl_limit = self._limit(hl_book, hl_buy, float(qty), slip)
        lt_limit = self._limit(lt_book, lt_buy, float(qty), slip)
        if hl_limit is None or lt_limit is None:
            return
        plan = OpenPlan(direction=best.direction, qty=qty, hl_buy=hl_buy, lt_buy=lt_buy, hl_limit=hl_limit,
                        lt_limit=lt_limit, view=best, aligned=aligned_view, normal_bp=normal_bp,
                        skew_ms=skew_ms, signal_ns=signal_ns, quote=quote)
        sym.busy = True
        sym.hold.clear()
        sym.n_fire += 1
        self._spawn(self._open(sym, plan))

    def _check_exit(self, sym: Sym, hl_book: LocalBook, lt_book: LocalBook, aligned_book: Optional[LocalBook],
                    skew_ms: float, signal_ns: int, now: float) -> None:
        position = sym.position
        assert position is not None
        if sym.lock:
            return
        pair = sym.pair
        quote = make_quote(hl_book, lt_book, position.max_qty)
        if quote is None:
            sym.last["mark"] = None
            return
        fee_hl, fee_lt = float(pair.fee_hl), float(pair.fee_lt)
        mark = mark_position(position, quote, fee_hl, fee_lt)
        sym.last["mark"] = mark.view()
        rules = self._exit_rules(pair.symbol)
        held = now - position.opened_at
        reason = exit_reason(mark.net_bp, held, rules)
        if reason is None:
            return
        if self.cfg.strategy.lag_guard:
            # 对齐口径也得成立（不然就是 Entropy 行情滞后造成的假盈利 / 假止损）
            if aligned_book is None:
                aligned_book = self._lt_book_at(sym, self._aligned_time_ms(hl_book, now * 1000))
            aligned_quote = make_quote(hl_book, aligned_book, position.max_qty) if aligned_book is not None else None
            if aligned_quote is None:
                return
            aligned_mark = mark_position(position, aligned_quote, fee_hl, fee_lt)
            if exit_reason(aligned_mark.net_bp, held, rules) != reason:
                sym.n_phantom += 1
                return
        self._fire_close(sym, reason, hl_book, lt_book, mark, skew_ms, signal_ns)

    def _fire_close(self, sym: Sym, reason: str, hl_book: LocalBook, lt_book: LocalBook, mark: Optional[Mark],
                    skew_ms: float, signal_ns: int) -> bool:
        position = sym.position
        if position is None or sym.busy:
            return False
        slip = self.cfg.execution.ioc_slippage_bp
        hl_buy = position.direction == LONG_LT     # Entropy 腿是空 → 买回
        lt_buy = position.direction == LONG_HL
        hl_limit = self._limit(hl_book, hl_buy, float(position.qty_hl), slip)
        lt_limit = self._limit(lt_book, lt_buy, float(position.qty_lt), slip)
        if hl_limit is None or lt_limit is None:
            return False
        plan = ClosePlan(reason=reason, hl_buy=hl_buy, lt_buy=lt_buy, hl_limit=hl_limit, lt_limit=lt_limit,
                         mark=mark, skew_ms=skew_ms, signal_ns=signal_ns)
        sym.busy = True
        self._spawn(self._close(sym, plan))
        return True

    def _maybe_sample(self, sym: Sym, hl_book: LocalBook, lt_book: LocalBook, quote: Optional[Quote],
                      aligned: Optional[Quote], normal_bp: Optional[float], fees_bp: float, skew_ms: float,
                      now: float) -> None:
        if not self.cfg.record_samples or now - sym.last_sample_at < self.cfg.sample_interval_sec:
            return
        sym.last_sample_at = now
        hl_sizes = hl_book.top_sizes() or (None, None)

        def r(value: Optional[float], digits: int = 3) -> Any:
            return "" if value is None else round(value, digits)

        row: Dict[str, Any] = {
            "ts_ms": int(now * 1000), "symbol": sym.pair.symbol, "skew_ms": round(skew_ms, 2),
            "hl_bid": hl_book.best_bid(), "hl_ask": hl_book.best_ask(),
            "lt_bid": lt_book.best_bid(), "lt_ask": lt_book.best_ask(),
            "hl_bid_sz": hl_sizes[0], "hl_ask_sz": hl_sizes[1],
            "basis_bp": r(mid_basis_bp(hl_book, lt_book)), "fees_bp": r(fees_bp), "normal_bp": r(normal_bp),
            "hl_lag_ms": r(hl_book.lag_ms, 0), "lt_lag_ms": r(lt_book.lag_ms, 0),
        }
        if quote is not None:
            e_lt, e_hl = quote.entry_bp(LONG_LT), quote.entry_bp(LONG_HL)
            cross = quote.exit_cross_bp(LONG_LT)
            row.update({"qty": quote.qty, "entry_long_lt_bp": r(e_lt), "entry_long_hl_bp": r(e_hl),
                        "exit_cross_bp": r(cross)})
            if normal_bp is not None:
                row["net_normal_long_lt_bp"] = r(e_lt - cross - fees_bp - normal_bp)
                row["net_normal_long_hl_bp"] = r(e_hl - quote.exit_cross_bp(LONG_HL) - fees_bp + normal_bp)
        if aligned is not None:
            row["al_entry_long_lt_bp"] = r(aligned.entry_bp(LONG_LT))
            row["al_entry_long_hl_bp"] = r(aligned.entry_bp(LONG_HL))
        try:
            self.store.sample(row, now)
        except OSError as error:
            log.warning("写样本失败：%s", error)

    # ================================================================ 小工具
    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)

    def _next_id(self, symbol: str) -> str:
        self._seq += 1
        return f"{time.strftime('%m%d%H%M%S', time.gmtime())}-{symbol}-{self._seq}"

    def _leg_dict(self, pair: Pair, leg: LegResult, stage: str) -> Dict[str, Any]:
        fee, estimated = leg.fee_usd, False
        if fee is None:
            rate = float(pair.fee_hl if leg.venue == HL else pair.fee_lt)
            fee, estimated = rate * leg.notional, True
        return {"v": leg.venue, "buy": leg.is_buy, "qty": str(leg.filled_qty), "px": leg.avg_px, "fee": fee,
                "est": estimated, "stage": stage, "status": leg.status, "oid": leg.order_id,
                "sent_ms": leg.sent_wall_ms, "send_ms": round(leg.send_ms, 2), "done_ms": round(leg.done_ms, 1),
                "limit": str(leg.limit_px) if leg.limit_px is not None else None, "detail": leg.detail}

    @staticmethod
    def _totals(legs: List[LegResult], venue: str) -> Tuple[Decimal, float]:
        """这一家这一批腿的 (成交量合计, 成交均价)。"""
        filled = Decimal(0)
        value = 0.0
        for leg in legs:
            if leg.venue == venue and leg.filled_qty > 0 and leg.avg_px:
                filled += leg.filled_qty
                value += float(leg.filled_qty) * leg.avg_px
        return filled, (value / float(filled) if filled > 0 else 0.0)

    @staticmethod
    def _cashflow(legs: List[Dict[str, Any]]) -> Tuple[float, float, bool, Dict[str, Decimal]]:
        """整个周期所有成交的现金流：(价差盈亏, 手续费, 手续费里有没有估的, 各家净持仓)。"""
        gross = 0.0
        fees = 0.0
        estimated = False
        net = {HL: Decimal(0), LT: Decimal(0)}
        for leg in legs:
            qty = Decimal(str(leg.get("qty") or "0"))
            if qty <= 0 or not leg.get("px"):
                continue
            value = float(qty) * float(leg["px"])
            gross += -value if leg["buy"] else value
            net[leg["v"]] += qty if leg["buy"] else -qty
            fees += float(leg.get("fee") or 0.0)
            estimated = estimated or bool(leg.get("est"))
        return gross, fees, estimated, net

    def _alert(self, symbol: str, text: str, **fields: Any) -> None:
        log.error("【%s】%s", symbol, text)
        self.alerts.appendleft({"ts": time.time(), "at": beijing(time.time()), "symbol": symbol, "text": text})
        self.store.event("alert", symbol=symbol, text=text, **fields)

    def _roll_day(self, now: float) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if self.daily["date"] != day:
            self.daily = {"date": day, "net_usd": 0.0, "cycles": 0}

    def save_state(self) -> None:
        state = {
            "saved_at": time.time(), "mode": self.cfg.mode, "paused": self.paused,
            "consecutive_failures": self.consecutive_failures, "daily": self.daily, "totals": self.totals,
            "positions": {s: sym.position.to_json() for s, sym in self.syms.items() if sym.position is not None},
            "locks": {s: {"reason": sym.lock, "until": sym.lock_until} for s, sym in self.syms.items() if sym.lock},
        }
        try:
            self.store.save_state(state)
        except OSError as error:
            log.error("状态落盘失败：%s", error)

    # ================================================================ 开仓
    async def _prepare(self, sym: Sym) -> bool:
        pair = sym.pair
        try:
            await asyncio.gather(self.hl.prepare(pair, self.cfg.strategy.leverage),
                                 self.lt.prepare(pair, self.cfg.strategy.leverage))
        except BrokerError as error:
            self.store.event("prepare_failed", symbol=pair.symbol, error=str(error))
            log.warning("%s 设杠杆 / 保证金模式没成功，2 分钟后再试：%s", pair.symbol, error)
            sym.cooldown_until = time.time() + 120
            return False
        sym.prepared = True
        self.store.event("prepared", symbol=pair.symbol, leverage=self.cfg.strategy.leverage)
        return True

    async def _retry_leg(self, sym: Sym, venue: str, is_buy: bool, qty: Decimal, reduce_only: bool) -> Optional[LegResult]:
        """按现在的盘口给某一家补发一张 IOC。盘口没了返回 None。"""
        pair = sym.pair
        book = self.hl_feed.book(pair.hl.coin) if venue == HL else self.lt_feed.book(pair.lt.market_id)
        if book is None or book.top() is None:
            return None
        limit = self._limit(book, is_buy, float(qty), self.cfg.execution.ioc_slippage_bp)
        if limit is None:
            return None
        return await self.brokers[venue].place_ioc(pair, is_buy, qty, limit, reduce_only)

    async def _open(self, sym: Sym, plan: OpenPlan) -> None:
        pair = sym.pair
        symbol = pair.symbol
        execution = self.cfg.execution
        legs: List[LegResult] = []
        stages: List[str] = []
        try:
            if self.cfg.live and execution.set_leverage and not sym.prepared:
                # 第一次碰这个合约：先把杠杆设好。这一次的信号已经旧了，不下单，等下一次。
                await self._prepare(sym)
                return
            fire_ms = (time.monotonic_ns() - plan.signal_ns) / 1e6
            self.store.event("open_fire", symbol=symbol, direction=plan.direction, qty=str(plan.qty),
                             signal=plan.view.view(), aligned=plan.aligned.view() if plan.aligned else None,
                             normal_bp=plan.normal_bp, skew_ms=round(plan.skew_ms, 2), fire_ms=round(fire_ms, 2),
                             hl_limit=str(plan.hl_limit), lt_limit=str(plan.lt_limit), hl_lag_p50=round(self.lag.p50))
            first = await asyncio.gather(
                self.hl.place_ioc(pair, plan.hl_buy, plan.qty, plan.hl_limit, False),
                self.lt.place_ioc(pair, plan.lt_buy, plan.qty, plan.lt_limit, False))
            legs.extend(first)
            stages.extend(["open", "open"])
            ref = plan.quote.ref
            is_buy = {HL: plan.hl_buy, LT: plan.lt_buy}

            # ---- 补齐缺的那条腿（只在交易所明确说「没成交 / 部分成交」时）----
            tries = 0
            while all(l.definitive for l in legs):
                hl_f, _ = self._totals(legs, HL)
                lt_f, _ = self._totals(legs, LT)
                gap = hl_f - lt_f
                if abs(float(gap)) * ref <= execution.dust_usd or tries >= execution.retry_missing_leg:
                    break
                lag_venue = LT if gap > 0 else HL
                last = [l for l in legs if l.venue == lag_venue][-1]
                need = venue_qty(pair, lag_venue, abs(gap))
                if last.status not in (UNFILLED, PARTIAL) or not venue_min_ok(pair, lag_venue, need, ref):
                    break
                tries += 1
                await asyncio.sleep(execution.retry_delay_sec)
                again = await self._retry_leg(sym, lag_venue, is_buy[lag_venue], need, False)
                if again is None:
                    break
                legs.append(again)
                stages.append("retry")

            hl_f, hl_px = self._totals(legs, HL)
            lt_f, lt_px = self._totals(legs, LT)
            leg_dicts = [self._leg_dict(pair, l, s) for l, s in zip(legs, stages)]
            self.store.event("open_legs", symbol=symbol, legs=leg_dicts)

            if not all(l.definitive for l in legs):
                self.consecutive_failures += 1
                await self._abnormal(sym, "开仓有一条腿结果不明", leg_dicts, plan.direction, wait=2.0,
                                     expected=self._expected(legs))
                return
            if hl_f == 0 and lt_f == 0:
                self.totals["misses"] += 1
                reasons = "；".join(f"{VENUE_NAMES[l.venue]}：{l.status} {l.detail}" for l in legs[:2])
                log.info("%s 两条腿都没成交，什么都没发生（%s）", symbol, reasons)
                self.store.event("open_miss", symbol=symbol, reasons=reasons)
                if any(l.status == "rejected" for l in legs):
                    sym.cooldown_until = time.time() + 60     # 被拒（多半是保证金 / 参数）：别马上再试
                return
            gap = hl_f - lt_f
            if abs(float(gap)) * ref > execution.dust_usd:
                self.consecutive_failures += 1
                if execution.on_single_leg == "unwind":
                    await self._unwind(sym, plan, legs, stages)
                else:
                    await self._abnormal(sym, "开仓只成交了一条腿（或两腿数量对不上）", leg_dicts, plan.direction,
                                         expected=self._expected(legs))
                return
            self.consecutive_failures = 0
            self._adopt_open(sym, plan, legs, stages, hl_f, hl_px, lt_f, lt_px)
        except Exception as error:  # noqa: BLE001
            log.exception("%s 开仓流程出错", symbol)
            self.consecutive_failures += 1
            await self._abnormal(sym, f"开仓流程里程序出错（{type(error).__name__}）",
                                 [self._leg_dict(pair, l, s) for l, s in zip(legs, stages)], plan.direction, wait=1.0)
        finally:
            sym.busy = False
            sym.cooldown_until = max(sym.cooldown_until, time.time() + self.cfg.strategy.cooldown_sec)
            if self.consecutive_failures >= self.cfg.strategy.max_consecutive_failures and not self.paused:
                self.paused = f"连续 {self.consecutive_failures} 次开仓异常，已暂停开新仓（已有仓位照常管）"
                self._alert("*", self.paused + "。查明原因后在面板点「恢复开仓」。")
            self.save_state()

    def _adopt_open(self, sym: Sym, plan: OpenPlan, legs: List[LegResult], stages: List[str],
                    hl_f: Decimal, hl_px: float, lt_f: Decimal, lt_px: float) -> None:
        pair = sym.pair
        leg_dicts = [self._leg_dict(pair, l, s) for l, s in zip(legs, stages)]
        open_fee = sum(float(d["fee"] or 0) for d in leg_dicts)
        fill_bp = fill_entry_bp(plan.direction, hl_px, lt_px)
        first_hl = next(l for l in legs if l.venue == HL)
        first_lt = next(l for l in legs if l.venue == LT)
        position = Position(
            id=self._next_id(pair.symbol), symbol=pair.symbol, direction=plan.direction, qty_hl=hl_f, qty_lt=lt_f,
            hl_px=hl_px, lt_px=lt_px, open_fee_usd=open_fee, opened_at=time.time(), mode=self.cfg.mode,
            signal_entry_bp=plan.view.entry_bp, fill_entry_bp=fill_bp, normal_bp=plan.normal_bp,
            net_normal_bp=plan.view.net_normal_bp, fee_estimated=any(d["est"] for d in leg_dicts),
            extra={"legs": leg_dicts, "open_skew_ms": round(plan.skew_ms, 2),
                   "open_hl_ms": round(first_hl.done_ms, 1), "open_lt_ms": round(first_lt.done_ms, 1),
                   "open_qty_hl": str(hl_f), "open_qty_lt": str(lt_f),
                   "open_notional": (hl_px * float(hl_f) + lt_px * float(lt_f)) / 2.0})
        sym.position = position
        self.totals["volume_entropy_usd"] += sum(l.notional for l in legs if l.venue == HL)
        self.totals["volume_lighter_usd"] += sum(l.notional for l in legs if l.venue == LT)
        log.info("开仓 %s %s 数量 %s：发现价差 %.2fbp → 实际成交价差 %.2fbp（损耗 %.2fbp）；Entropy %s@%.6g %.0fms，"
                 "Lighter %s@%.6g %.0fms", pair.symbol, DIRECTION_TEXT[plan.direction], hl_f, plan.view.entry_bp,
                 fill_bp, plan.view.entry_bp - fill_bp, "买" if plan.hl_buy else "卖", hl_px, first_hl.done_ms,
                 "买" if plan.lt_buy else "卖", lt_px, first_lt.done_ms)
        self.store.event("opened", symbol=pair.symbol, position=position.to_json())
        if self.cfg.live and position.fee_estimated:
            self._spawn(self._refine_open_fees(sym, position.id))

    async def _refine_fees(self, legs: List[Dict[str, Any]]) -> None:
        """把估算的 Entropy 手续费换成交易所实际扣的（查不到就保持估算）。"""
        pending = [d for d in legs if d.get("est") and d["v"] == HL and Decimal(str(d.get("qty") or "0")) > 0]
        if not pending:
            return
        probes = [LegResult(venue=HL, status=FILLED, is_buy=bool(d["buy"]), req_qty=Decimal(str(d["qty"])),
                            filled_qty=Decimal(str(d["qty"])), avg_px=d.get("px"), order_id=str(d.get("oid") or ""),
                            sent_wall_ms=int(d.get("sent_ms") or 0)) for d in pending]
        try:
            await asyncio.wait_for(self.hl.actual_fees(probes), timeout=12)
        except (asyncio.TimeoutError, BrokerError, OSError):
            return
        for row, probe in zip(pending, probes):
            if probe.fee_usd is not None:
                row["fee"] = probe.fee_usd
                row["est"] = False

    async def _refine_open_fees(self, sym: Sym, position_id: str) -> None:
        await asyncio.sleep(1.5)
        position = sym.position
        if position is None or position.id != position_id:
            return
        legs = position.extra.get("legs") or []
        await self._refine_fees(legs)
        if sym.position is position:
            position.open_fee_usd = sum(float(d.get("fee") or 0) for d in legs)
            position.fee_estimated = any(d.get("est") for d in legs)
            self.save_state()

    async def _unwind(self, sym: Sym, plan: OpenPlan, legs: List[LegResult], stages: List[str]) -> None:
        """on_single_leg = unwind：把多出来的那部分只减仓平掉。"""
        pair = sym.pair
        execution = self.cfg.execution
        ref = plan.quote.ref
        is_open_buy = {HL: plan.hl_buy, LT: plan.lt_buy}
        for _ in range(execution.retry_missing_leg + 1):
            hl_f, _ = self._net_filled(legs, HL, is_open_buy[HL])
            lt_f, _ = self._net_filled(legs, LT, is_open_buy[LT])
            gap = hl_f - lt_f
            if abs(float(gap)) * ref <= execution.dust_usd:
                break
            heavy = HL if gap > 0 else LT
            qty = venue_qty(pair, heavy, abs(gap))
            if qty <= 0:
                break
            back = await self._retry_leg(sym, heavy, not is_open_buy[heavy], qty, True)
            if back is None:
                break
            legs.append(back)
            stages.append("unwind")
            if not back.definitive or back.status == "rejected":
                break
            await asyncio.sleep(execution.retry_delay_sec)
        leg_dicts = [self._leg_dict(pair, l, s) for l, s in zip(legs, stages)]
        self.store.event("unwind_legs", symbol=pair.symbol, legs=leg_dicts)
        hl_f, hl_px = self._net_filled(legs, HL, is_open_buy[HL])
        lt_f, lt_px = self._net_filled(legs, LT, is_open_buy[LT])
        if not all(l.definitive for l in legs):
            await self._abnormal(sym, "回滚单腿时结果不明", leg_dicts, plan.direction, wait=2.0,
                                 expected=self._expected(legs))
        elif hl_f == 0 and lt_f == 0:
            self._record_cycle(sym, None, leg_dicts, "unwound_single_leg", plan=plan)
            log.warning("%s 开仓只成交了一条腿，已把它平掉（回滚）", pair.symbol)
        elif abs(float(hl_f - lt_f)) * ref <= execution.dust_usd and hl_f > 0 and lt_f > 0:
            self._adopt_open(sym, plan, legs, stages, hl_f, hl_px, lt_f, lt_px)
        else:
            await self._abnormal(sym, "单腿没能回滚干净", leg_dicts, plan.direction, expected=self._expected(legs))

    @staticmethod
    def _net_filled(legs: List[LegResult], venue: str, open_is_buy: bool) -> Tuple[Decimal, float]:
        """开仓方向上的净成交量（开仓腿 − 回滚腿）与开仓腿均价。"""
        opened = Decimal(0)
        value = 0.0
        closed = Decimal(0)
        for leg in legs:
            if leg.venue != venue or leg.filled_qty <= 0 or not leg.avg_px:
                continue
            if leg.is_buy == open_is_buy:
                opened += leg.filled_qty
                value += float(leg.filled_qty) * leg.avg_px
            else:
                closed += leg.filled_qty
        return opened - closed, (value / float(opened) if opened > 0 else 0.0)

    # ================================================================ 平仓
    async def _close(self, sym: Sym, plan: ClosePlan) -> None:
        pair = sym.pair
        symbol = pair.symbol
        execution = self.cfg.execution
        position = sym.position
        legs: List[LegResult] = []
        try:
            if position is None:
                return
            fire_ms = (time.monotonic_ns() - plan.signal_ns) / 1e6 if plan.signal_ns else 0.0
            self.store.event("close_fire", symbol=symbol, id=position.id, reason=plan.reason,
                             mark=plan.mark.view() if plan.mark else None, skew_ms=round(plan.skew_ms, 2),
                             fire_ms=round(fire_ms, 2), hl_limit=str(plan.hl_limit), lt_limit=str(plan.lt_limit))
            hl_sign = Decimal(1) if position.direction == LONG_HL else Decimal(-1)
            base = {HL: position.qty_hl * hl_sign, LT: position.qty_lt * -hl_sign}     # 平仓前两家的带符号仓位
            first = await asyncio.gather(
                self.hl.place_ioc(pair, plan.hl_buy, position.qty_hl, plan.hl_limit, True),
                self.lt.place_ioc(pair, plan.lt_buy, position.qty_lt, plan.lt_limit, True))
            legs.extend(first)
            remaining = {HL: position.qty_hl - first[0].filled_qty, LT: position.qty_lt - first[1].filled_qty}
            is_buy = {HL: plan.hl_buy, LT: plan.lt_buy}
            for venue in (HL, LT):       # 没平完的那条腿按现在的盘口再发（只减仓，不会开反向仓）
                tries = 0
                while remaining[venue] > 0 and tries < execution.retry_missing_leg:
                    last = [l for l in legs if l.venue == venue][-1]
                    if last.status not in (UNFILLED, PARTIAL):
                        break
                    tries += 1
                    await asyncio.sleep(execution.retry_delay_sec)
                    again = await self._retry_leg(sym, venue, is_buy[venue], remaining[venue], True)
                    if again is None:
                        break
                    legs.append(again)
                    remaining[venue] -= again.filled_qty
            close_dicts = [self._leg_dict(pair, l, "close") for l in legs]
            self.store.event("close_legs", symbol=symbol, id=position.id, legs=close_dicts)
            all_legs = position.extra.setdefault("legs", [])
            all_legs.extend(close_dicts)
            closed_hl, closed_lt = position.qty_hl - remaining[HL], position.qty_lt - remaining[LT]
            self.totals["volume_entropy_usd"] += sum(l.notional for l in legs if l.venue == HL)
            self.totals["volume_lighter_usd"] += sum(l.notional for l in legs if l.venue == LT)
            position.extra["close_hl_ms"] = round(first[0].done_ms, 1)
            position.extra["close_lt_ms"] = round(first[1].done_ms, 1)
            position.extra["close_signal_net_bp"] = plan.mark.net_bp if plan.mark else None

            if not all(l.definitive for l in legs):
                position.qty_hl, position.qty_lt = max(remaining[HL], Decimal(0)), max(remaining[LT], Decimal(0))
                await self._abnormal(sym, "平仓有一条腿结果不明", close_dicts, position.direction, wait=2.0,
                                     closing=True, expected=self._expected(legs, base))
                return
            if remaining[HL] <= 0 and remaining[LT] <= 0:
                if self.cfg.live:
                    await self._refine_fees(all_legs)
                self._record_cycle(sym, position, all_legs, plan.reason)
                sym.position = None
                return
            # 没平干净
            fraction = float(max(remaining[HL], remaining[LT])) / position.max_qty if position.max_qty > 0 else 0.0
            position.qty_hl, position.qty_lt = max(remaining[HL], Decimal(0)), max(remaining[LT], Decimal(0))
            position.open_fee_usd *= fraction
            ref = (position.hl_px + position.lt_px) / 2.0
            balanced = abs(float(position.qty_hl - position.qty_lt)) * ref <= execution.dust_usd
            if balanced and position.qty_hl > 0 and position.qty_lt > 0:
                log.warning("%s 平仓只平掉一部分（Entropy 平 %s、Lighter 平 %s），剩下的两腿还对冲着，下次信号继续平",
                            symbol, closed_hl, closed_lt)
                self.store.event("close_partial", symbol=symbol, id=position.id,
                                 remaining={"hl": str(position.qty_hl), "lt": str(position.qty_lt)})
            else:
                await self._abnormal(sym, "平仓只平掉了一条腿", close_dicts, position.direction, closing=True,
                                     expected=self._expected(legs, base))
        except Exception as error:  # noqa: BLE001
            log.exception("%s 平仓流程出错", symbol)
            await self._abnormal(sym, f"平仓流程里程序出错（{type(error).__name__}）",
                                 [self._leg_dict(pair, l, "close") for l in legs],
                                 position.direction if position else "", wait=1.0, closing=True)
        finally:
            sym.busy = False
            sym.cooldown_until = max(sym.cooldown_until, time.time() + self.cfg.strategy.cooldown_sec)
            self.save_state()

    def _record_cycle(self, sym: Sym, position: Optional[Position], legs: List[Dict[str, Any]], reason: str,
                      plan: Optional[OpenPlan] = None) -> None:
        """一个周期结束（两边都回到空仓）：按全部成交的现金流记一行。"""
        pair = sym.pair
        now = time.time()
        gross, fees, estimated, net = self._cashflow(legs)
        flat = net[HL] == 0 and net[LT] == 0
        net_usd = gross - fees
        if position is not None:
            notional = position.extra.get("open_notional") or position.notional
            opened_at = position.opened_at
        else:
            opened = [d for d in legs if d["stage"] in ("open", "retry") and d.get("px")]
            notional = sum(float(d["qty"]) * float(d["px"]) for d in opened) or 1.0
            opened_at = now
        net_bp = net_usd / notional * 1e4 if notional else 0.0

        def close_px(venue: str) -> Any:
            rows = [d for d in legs if d["v"] == venue and d["stage"] in ("close", "unwind") and d.get("px")
                    and Decimal(str(d["qty"])) > 0]
            qty = sum(float(d["qty"]) for d in rows)
            return round(sum(float(d["qty"]) * float(d["px"]) for d in rows) / qty, 8) if qty else ""

        signal_entry = position.signal_entry_bp if position else (plan.view.entry_bp if plan else 0.0)
        fill_entry = position.fill_entry_bp if position else 0.0
        extra = position.extra if position else {}
        row = {
            "id": position.id if position else self._next_id(pair.symbol), "mode": self.cfg.mode,
            "symbol": pair.symbol, "direction": position.direction if position else (plan.direction if plan else ""),
            "opened_at": beijing(opened_at), "closed_at": beijing(now), "hold_sec": round(now - opened_at, 1),
            "qty_hl": extra.get("open_qty_hl", str(position.qty_hl) if position else ""),
            "qty_lt": extra.get("open_qty_lt", str(position.qty_lt) if position else ""),
            "notional_usd": round(notional, 4),
            "signal_entry_bp": round(signal_entry, 3), "fill_entry_bp": round(fill_entry, 3) if position else "",
            "open_slip_bp": round(signal_entry - fill_entry, 3) if position and not position.adopted else "",
            "normal_bp": "" if not position or position.normal_bp is None else round(position.normal_bp, 3),
            "net_normal_bp_at_open": "" if not position or position.net_normal_bp is None
            else round(position.net_normal_bp, 3),
            "hl_open_px": position.hl_px if position else "", "lt_open_px": position.lt_px if position else "",
            "hl_close_px": close_px(HL), "lt_close_px": close_px(LT),
            "signal_close_net_bp": "" if extra.get("close_signal_net_bp") is None
            else round(extra["close_signal_net_bp"], 3),
            "gross_usd": round(gross, 6), "fee_usd": round(fees, 6), "net_usd": round(net_usd, 6),
            "net_bp": round(net_bp, 3), "fee_estimated": int(estimated), "close_reason": reason,
            "open_skew_ms": extra.get("open_skew_ms", ""), "open_hl_ms": extra.get("open_hl_ms", ""),
            "open_lt_ms": extra.get("open_lt_ms", ""), "close_hl_ms": extra.get("close_hl_ms", ""),
            "close_lt_ms": extra.get("close_lt_ms", ""),
            "note": ("" if flat else "现金流两边没归零，盈亏数不可信") + ("接管的仓位" if position and position.adopted else ""),
        }
        try:
            self.store.trade(row)
        except OSError as error:
            log.error("写 trades.csv 失败：%s", error)
        self.store.event("cycle", **row)
        self.recent.appendleft(row)
        if flat:
            self._roll_day(now)
            self.daily["net_usd"] += net_usd
            self.daily["cycles"] += 1
            self.totals["cycles"] += 1
            self.totals["net_usd"] += net_usd
            self.totals["gross_usd"] += gross
            self.totals["fee_usd"] += fees
            self.totals["wins"] += 1 if net_usd > 0 else 0
        log.info("平仓 %s（%s）：持有 %.0f 秒，价差盈亏 %+.4f 美元，手续费 %.4f%s，净 %+.4f 美元（%+.2fbp）",
                 pair.symbol, reason, now - opened_at, gross, fees, "（含估算）" if estimated else "", net_usd, net_bp)

    # ================================================================ 异常 / 对账
    async def _read_positions(self) -> Tuple[Dict[str, VenuePosition], Dict[str, VenuePosition]]:
        hl_pos, lt_pos = await asyncio.gather(self.hl.positions(), self.lt.positions())
        return hl_pos, lt_pos

    @staticmethod
    def _describe(venue: str, position: Optional[VenuePosition]) -> str:
        if position is None or position.qty == 0:
            return f"{VENUE_NAMES[venue]} 空仓"
        side = "多" if position.qty > 0 else "空"
        return f"{VENUE_NAMES[venue]} {side} {abs(position.qty)} @{position.entry_px:.6g}"

    @staticmethod
    def _expected(legs: List[LegResult], base: Optional[Dict[str, Decimal]] = None) -> Dict[str, Optional[Decimal]]:
        """按这一批腿的成交，两家现在各自应该有多少仓位（带符号）。哪一家有结果不明的腿，哪一家就是 None。"""
        out: Dict[str, Optional[Decimal]] = {}
        for venue in (HL, LT):
            mine = [l for l in legs if l.venue == venue]
            if any(not l.definitive for l in mine):
                out[venue] = None
                continue
            total = (base or {}).get(venue, Decimal(0))
            for leg in mine:
                total += leg.filled_qty if leg.is_buy else -leg.filled_qty
            out[venue] = total
        return out

    async def _abnormal(self, sym: Sym, why: str, legs: List[Dict[str, Any]], direction: str,
                        wait: float = 0.5, closing: bool = False,
                        expected: Optional[Dict[str, Optional[Decimal]]] = None) -> None:
        """单腿 / 结果不明：先锁住这个合约，读两家的真实持仓，能确定的就自己判定，确定不了就报出来等人处理。

        expected = 按成交记录两家各自应有的仓位（None = 那一家有结果不明的腿，或程序出错不知道）。
        读回的持仓只有在「和确定的成交记录对得上」并且「隔 1.5 秒读两次一样」时才用来解锁 / 接管：
        交易所的持仓读数会滞后，拿一份滞后的「空仓」读数去解锁，就会把一条真实的单腿当成没事。
        """
        self.totals["abnormal"] += 1
        symbol = sym.pair.symbol
        hold = self.cfg.execution.lock_after_single_leg_sec
        sym.lock = why
        sym.lock_until = time.time() + hold if hold > 0 else 0.0
        fills = "；".join(
            f"{VENUE_NAMES[d['v']]} {'买' if d['buy'] else '卖'} {d['qty']}"
            f"{'@%.6g' % d['px'] if d.get('px') else ''}（{d['status']}{'：' + d['detail'] if d.get('detail') else ''}）"
            for d in legs) or "没有成交记录"
        outcome = "error"
        try:
            await asyncio.sleep(wait * self.settle_scale)
            first = await self._read_positions()
            await asyncio.sleep(1.5 * self.settle_scale)
            second = await self._read_positions()
            same = all(
                (a.get(symbol).qty if a.get(symbol) else Decimal(0)) == (b.get(symbol).qty if b.get(symbol) else Decimal(0))
                for a, b in zip(first, second))
            if same:
                outcome = await self._reconcile(sym, announce=False, known=second, expected=expected or {})
            else:
                outcome = "stale"
                sym.last["real"] = (f"{self._describe(HL, second[0].get(symbol))}；{self._describe(LT, second[1].get(symbol))}"
                                    "（1.5 秒内两次读数不一样，还在变）")
        except Exception as error:  # noqa: BLE001
            sym.last["real"] = f"读取失败：{type(error).__name__}: {error}"[:200]
        real = sym.last.get("real", "真实持仓没读到")
        if outcome == "flat":
            if closing and sym.position is not None:
                self._record_cycle(sym, sym.position, sym.position.extra.get("legs") or [], "closed_after_unknown")
                sym.position = None
            self._alert(symbol, f"{why}。各腿：{fills}。读回两家真实持仓：都是空仓，没有留下敞口，已解锁。", legs=legs)
        elif outcome == "hedged":
            self._alert(symbol, f"{why}。各腿：{fills}。读回两家真实持仓：{real}，是对冲好的，按这笔接管，已解锁。", legs=legs)
        else:
            if not sym.lock:
                sym.lock = why
            unlock = f"{hold / 60:.0f} 分钟后自动再核对一次" if hold > 0 else "不会自动解锁"
            self._alert(symbol,
                        f"{why}。各腿：{fills}。两家真实持仓：{real}。已锁住 {symbol}（不再自动开 / 平），其它合约照常。"
                        f"请到交易所手动处理成「两边都空仓」或「两边对冲」，然后在面板点「解锁」（{unlock}）。", legs=legs)

    async def _reconcile(self, sym: Sym, announce: bool = True,
                         known: Optional[Tuple[Dict[str, VenuePosition], Dict[str, VenuePosition]]] = None,
                         expected: Optional[Dict[str, Optional[Decimal]]] = None) -> str:
        """拿两家真实持仓核对这个合约：
        'flat' 都空 / 'hedged' 对冲 / 'mismatch' 对不上 / 'stale' 读数和确定的成交记录矛盾 / 'error' 读不到。

        flat、hedged 会解锁（hedged 时台账对不上就按实仓接管）；其余保持锁住。
        """
        pair = sym.pair
        symbol = pair.symbol
        try:
            hl_pos, lt_pos = known if known is not None else await self._read_positions()
        except (BrokerError, OSError, asyncio.TimeoutError) as error:
            sym.last["real"] = f"读取失败：{error}"
            if not sym.lock:
                sym.lock = "读不到真实持仓"
            return "error"
        except Exception as error:  # noqa: BLE001
            sym.last["real"] = f"读取失败：{type(error).__name__}"
            if not sym.lock:
                sym.lock = "读不到真实持仓"
            return "error"
        a, b = hl_pos.get(symbol), lt_pos.get(symbol)
        sym.last["real"] = f"{self._describe(HL, a)}；{self._describe(LT, b)}"
        qa = a.qty if a else Decimal(0)
        qb = b.qty if b else Decimal(0)
        for venue, real_qty in ((HL, qa), (LT, qb)):
            want = (expected or {}).get(venue)
            if want is not None and want != real_qty:
                sym.last["real"] += f"（{VENUE_NAMES[venue]} 按成交记录应为 {want}，读数对不上，可能滞后）"
                if not sym.lock:
                    sym.lock = "持仓读数和成交记录对不上"
                return "stale"
        if qa == 0 and qb == 0:
            if sym.position is not None and announce:
                log.warning("%s 台账里有仓位，但两家都是空仓：按已平处理（盈亏未知，不计入统计）", symbol)
                self.store.event("dropped", symbol=symbol, position=sym.position.to_json())
                sym.position = None
            sym.lock, sym.lock_until = "", 0.0
            return "flat"
        ref = (a.entry_px if a and a.entry_px else 0.0) or (b.entry_px if b and b.entry_px else 0.0)
        opposite = (qa > 0 > qb) or (qa < 0 < qb)
        if opposite and abs(float(abs(qa) - abs(qb))) * ref <= self.cfg.execution.dust_usd:
            direction = LONG_HL if qa > 0 else LONG_LT
            current = sym.position
            if current is None or current.direction != direction or current.qty_hl != abs(qa) or \
                    current.qty_lt != abs(qb):
                assert a is not None and b is not None
                fee = float(pair.fee_hl) * float(abs(qa)) * a.entry_px + float(pair.fee_lt) * float(abs(qb)) * b.entry_px
                legs = [{"v": HL, "buy": qa > 0, "qty": str(abs(qa)), "px": a.entry_px,
                         "fee": float(pair.fee_hl) * float(abs(qa)) * a.entry_px, "est": True, "stage": "open",
                         "status": "adopted", "oid": "", "sent_ms": 0},
                        {"v": LT, "buy": qb > 0, "qty": str(abs(qb)), "px": b.entry_px,
                         "fee": float(pair.fee_lt) * float(abs(qb)) * b.entry_px, "est": True, "stage": "open",
                         "status": "adopted", "oid": "", "sent_ms": 0}]
                sym.position = Position(
                    id=self._next_id(symbol), symbol=symbol, direction=direction, qty_hl=abs(qa), qty_lt=abs(qb),
                    hl_px=a.entry_px, lt_px=b.entry_px, open_fee_usd=fee,
                    opened_at=current.opened_at if current else time.time(), mode=self.cfg.mode,
                    fill_entry_bp=fill_entry_bp(direction, a.entry_px, b.entry_px), adopted=True,
                    extra={"legs": legs})
                log.warning("%s 按交易所实仓接管：%s", symbol, sym.last["real"])
                self.store.event("adopted", symbol=symbol, position=sym.position.to_json())
            sym.lock, sym.lock_until = "", 0.0
            return "hedged"
        if not sym.lock:
            sym.lock = "两边持仓不对冲"
        return "mismatch"

    async def startup_reconcile(self) -> None:
        """启动：读回上次的状态；实盘以交易所真实持仓为准。"""
        state = self.store.load_state()
        same_mode = state.get("mode") == self.cfg.mode
        self._roll_day(time.time())
        if same_mode:
            saved_daily = state.get("daily") or {}
            if saved_daily.get("date") == self.daily["date"]:
                self.daily.update({"net_usd": float(saved_daily.get("net_usd") or 0),
                                   "cycles": int(saved_daily.get("cycles") or 0)})
            for key, value in (state.get("totals") or {}).items():
                if key in self.totals and isinstance(value, (int, float)):
                    self.totals[key] = value
            self.paused = str(state.get("paused") or "")
            for symbol, raw in (state.get("positions") or {}).items():
                sym = self.syms.get(symbol)
                if sym is None:
                    log.warning("上次的状态里有 %s 的仓位，但它现在不在配对里：不管它，请自己核对", symbol)
                    continue
                try:
                    sym.position = Position.from_json(raw)
                except (KeyError, ValueError, ArithmeticError) as error:
                    log.error("状态文件里 %s 的仓位读不懂（%s）", symbol, error)
            for symbol, raw in (state.get("locks") or {}).items():
                if symbol in self.syms:
                    self.syms[symbol].lock = str((raw or {}).get("reason") or "上次留下的锁")
                    self.syms[symbol].lock_until = float((raw or {}).get("until") or 0)
        elif state:
            log.warning("上次是 %s 模式、这次是 %s 模式：不沿用上次的仓位记录", state.get("mode"), self.cfg.mode)

        if not self.cfg.live:
            for symbol, sym in self.syms.items():     # 纸面：把没平的纸面仓位放回模拟券商
                position = sym.position
                if position is None:
                    continue
                sign = Decimal(1) if position.direction == LONG_HL else Decimal(-1)
                for broker, qty, px in ((self.hl, position.qty_hl * sign, position.hl_px),
                                        (self.lt, position.qty_lt * -sign, position.lt_px)):
                    seed = getattr(broker, "seed", None)
                    if seed:
                        seed(symbol, qty, px)
            return
        known = await self._read_positions()     # 读不到就直接抛：实盘不知道真实持仓不能启动
        for symbol, sym in self.syms.items():
            outcome = await self._reconcile(sym, known=known)
            if outcome == "mismatch":
                self._alert(symbol, f"启动核对：两家持仓不对冲（{sym.last.get('real')}）。已锁住 {symbol}，"
                                    "请手动处理后在面板点「解锁」。")
            elif outcome == "hedged":
                log.info("%s 启动核对：持仓对冲，继续管（%s）", symbol, sym.last.get("real"))
        self.save_state()

    # ================================================================ 后台任务
    async def _baseline_loop(self) -> None:
        last_save = time.time()
        while not self._stop.is_set():
            await asyncio.sleep(self.baseline.sample_sec)
            now = time.time()
            for symbol, sym in self.syms.items():
                hl_book = self.hl_feed.book(sym.pair.hl.coin)
                lt_book = self.lt_feed.book(sym.pair.lt.market_id)
                if hl_book is None or lt_book is None:
                    continue
                basis = mid_basis_bp(hl_book, lt_book)
                if basis is not None:
                    self.baseline.add(symbol, now, basis)
            if now - last_save >= 60:
                last_save = now
                try:
                    self.baseline.save(self.store.baseline_path)
                except OSError as error:
                    log.warning("正常基差落盘失败：%s", error)

    async def _housekeeping(self) -> None:
        last_balance = 0.0
        last_log = time.time()
        while not self._stop.is_set():
            await asyncio.sleep(1.0)
            now = time.time()
            self._roll_day(now)
            self.store.flush()
            for sym in self.syms.values():        # 到期的锁：再读一次真实持仓，处理好了就解锁
                if sym.lock and sym.lock_until and now >= sym.lock_until and not sym.busy:
                    sym.lock_until = now + max(60.0, self.cfg.execution.lock_after_single_leg_sec)
                    outcome = await self._reconcile(sym)
                    if outcome in ("flat", "hedged"):
                        log.info("%s 到期复核：%s，已解锁（%s）", sym.pair.symbol, outcome, sym.last.get("real"))
                        self.save_state()
            if now - last_balance >= 120:
                last_balance = now
                try:
                    hl_balance, lt_balance = await asyncio.gather(self.hl.balance(), self.lt.balance())
                    self.balances = {"at": beijing(now), "entropy": hl_balance, "lighter": lt_balance}
                except Exception as error:  # noqa: BLE001
                    self.balances = {"at": beijing(now), "error": f"{type(error).__name__}: {error}"[:200]}
            if now - last_log >= 300:
                last_log = now
                sync = sum(s.n_sync for s in self.syms.values())
                raw = sum(s.n_raw for s in self.syms.values())
                phantom = sum(s.n_phantom for s in self.syms.values())
                log.info("运行 %.0f 分钟：同步样本 %d，过门槛 %d（其中滞后假信号 %d），发单 %d，完成周期 %d，累计净 %+.4f 美元；"
                         "Entropy 推送延迟 P50 %.0fms", (now - self.started_at) / 60, sync, raw, phantom,
                         sum(s.n_fire for s in self.syms.values()), self.totals["cycles"], self.totals["net_usd"],
                         self.lag.p50)

    async def _warm_prepare(self) -> None:
        """实盘启动后慢慢把每个合约的杠杆设好（Lighter 限频紧，3 秒一个），信号来时就不用现设。"""
        await asyncio.sleep(5)
        for sym in self.syms.values():
            if self._stop.is_set():
                return
            if sym.prepared or sym.busy or sym.position is not None or sym.lock:
                continue
            await self._prepare(sym)
            await asyncio.sleep(3)

    async def run(self) -> None:
        loaded = self.baseline.load(self.store.baseline_path)
        if loaded:
            log.info("读回正常基差样本 %d 条", loaded)
        self._tasks = [asyncio.create_task(self.hl_feed.run()), asyncio.create_task(self.lt_feed.run()),
                       asyncio.create_task(self._baseline_loop()), asyncio.create_task(self._housekeeping())]
        if self.cfg.live and self.cfg.execution.set_leverage:
            self._tasks.append(asyncio.create_task(self._warm_prepare()))
        await self._stop.wait()

    async def stop(self) -> None:
        """停：不再开新仓，等在途的单子有结果，落盘。**不会**自动平掉已有的对冲仓位。"""
        self.paused = self.paused or "正在停止"
        self._stop.set()
        deadline = time.time() + 20
        while self._jobs and time.time() < deadline:
            await asyncio.sleep(0.2)
        self.hl_feed.stop()
        self.lt_feed.stop()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            self.baseline.save(self.store.baseline_path)
        except OSError:
            pass
        if self.paused == "正在停止":
            self.paused = ""
        self.save_state()

    # ================================================================ 面板操作
    def pause(self, reason: str = "手动暂停") -> None:
        self.paused = reason
        self.store.event("paused", reason=reason)
        self.save_state()

    def resume(self) -> None:
        self.paused = ""
        self.consecutive_failures = 0
        self.store.event("resumed")
        self.save_state()

    async def unlock(self, symbol: str) -> str:
        sym = self.syms.get(symbol)
        if sym is None:
            return "没有这个合约"
        if sym.busy:
            return "这个合约有单子在途，稍后再试"
        outcome = await self._reconcile(sym)
        self.save_state()
        real = sym.last.get("real", "")
        if outcome == "flat":
            return f"已解锁：两家都是空仓（{real}）"
        if outcome == "hedged":
            return f"已解锁：两家持仓对冲，继续管（{real}）"
        if outcome == "error":
            return f"没解锁：{real}"
        return f"没解锁：两家持仓还是不对冲（{real}）。先手动处理成都空仓或对冲。"

    def close_now(self, symbol: str) -> str:
        """手动立即平仓：按现在的盘口发两条只减仓 IOC（不看同步、不看盈亏）。"""
        sym = self.syms.get(symbol)
        if sym is None or sym.position is None:
            return "这个合约没有仓位"
        if sym.busy:
            return "这个合约有单子在途"
        if sym.lock:
            return "这个合约锁着：先处理并解锁"
        hl_book = self.hl_feed.book(sym.pair.hl.coin)
        lt_book = self.lt_feed.book(sym.pair.lt.market_id)
        if hl_book is None or lt_book is None or hl_book.top() is None or lt_book.top() is None:
            return "盘口不可用，没有发单"
        quote = make_quote(hl_book, lt_book, sym.position.max_qty)
        mark = mark_position(sym.position, quote, float(sym.pair.fee_hl), float(sym.pair.fee_lt)) if quote else None
        if self._fire_close(sym, "manual", hl_book, lt_book, mark, 0.0, time.monotonic_ns()):
            return "已发出平仓单"
        return "没有发单（盘口取不到限价）"

    # ================================================================ 状态
    def status(self) -> Dict[str, Any]:
        now = time.time()
        rows = []
        for symbol, sym in self.syms.items():
            pair = sym.pair
            count, span = self.baseline.progress(symbol)
            normal = self.baseline.normal(symbol, now)
            position = sym.position
            rows.append({
                "symbol": symbol, "hl_coin": pair.hl.coin, "lt_market": pair.lt.market_id,
                "fee_rt_bp": round(pair.fee_round_trip_bp, 3),
                "updates": {"hl": sym.n_hl, "lt": sym.n_lt}, "synced": sym.n_sync, "raw": sym.n_raw,
                "phantom": sym.n_phantom, "noalign": sym.n_noalign, "fired": sym.n_fire,
                "sync_age_sec": round(now - sym.last_sync_at, 1) if sym.last_sync_at else None,
                "baseline": {"count": count, "span_sec": round(span), "ready": normal is not None,
                             "median": round(normal.median, 3) if normal else None,
                             "p10": round(normal.p10, 3) if normal else None,
                             "p90": round(normal.p90, 3) if normal else None},
                "last": sym.last, "lock": sym.lock, "busy": sym.busy,
                "lock_until": beijing(sym.lock_until) if sym.lock_until else "",
                "cooldown_sec": max(0.0, round(sym.cooldown_until - now, 1)),
                "position": None if position is None else {
                    **position.to_json(), "opened": beijing(position.opened_at),
                    "held_sec": round(now - position.opened_at), "direction_text": DIRECTION_TEXT[position.direction],
                    "notional": round(position.notional, 2), "mark": sym.last.get("mark")},
            })
        cycles = self.totals["cycles"]
        return {
            "now": beijing(now), "mode": self.cfg.mode, "uptime_sec": round(now - self.started_at),
            "session": us_session(now), "blocked": self.opening_blocked(now), "paused": self.paused,
            "sync_ms": self.cfg.strategy.sync_ms, "lag_guard": self.cfg.strategy.lag_guard,
            "entry_mode": self.cfg.strategy.entry.mode,
            "hl_lag_ms": {"p50": round(self.lag.p50), "p90": round(self.lag.p90), "n": self.lag.count},
            "feeds": {"entropy": self.hl_feed.stats.view(), "lighter": self.lt_feed.stats.view()},
            "brokers": {"entropy": self.hl.health(), "lighter": self.lt.health()},
            "balances": self.balances, "daily": self.daily,
            "totals": {**self.totals, "win_rate": round(self.totals["wins"] / cycles, 3) if cycles else None},
            "symbols": rows, "recent": list(self.recent), "alerts": list(self.alerts),
        }
