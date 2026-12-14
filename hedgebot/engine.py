"""单币种叠单对冲引擎。

怎么跑
------
一次只做面板上选中的那一个币。仓位按「单」叠：每单 = 两家各一条腿，数量相等、方向相反。
  开一单：贵的那边卖、便宜的那边买，两张带限价保护的 IOC。
  平一单：把「现在平掉最赚」的那一单两条腿只减仓平掉。
  单数到了上限（max_units）只平不开；手里没单时两个方向都能开，有单时同方向的信号加一单。
  两家都是净持仓，手里有单时反方向开仓其实就是平仓。two_way（默认开）：反方向的信号达标了就平掉一单
  （挑成交价差最好的那一单，它自己亏着也平，亏损落袋），平到 0 以后下一个信号哪边达标开哪边。
  two_way 关掉 = 反方向的信号不理，只等手里的单自己够门槛才平（价差一直不回来就会卡住）。

什么时候开 / 平（单位 bp = 0.01%）
  正常基差 = 最近 baseline_samples 个中间价基差样本的中位数（启动后先采够这么多个才开仓）。
  开：按现在的盘口开、等基差回到正常水平再平，扣掉两次穿价和往返手续费，预计净利 >= profit_bp。
  平：这一单按现在的盘口平掉，用它真实的开仓成交价算、扣完手续费，净利 >= profit_bp。

同步与防假同步
  只有两家最新一条行情的到达时间差 <= sync_ms（默认 5ms）的那一刻才算同步样本，只在同步样本上判断。
  Entropy 的行情到手时已经是 0.25～0.4 秒前的盘口，所以信号还要在「Entropy 最新盘口 vs Lighter 在那个时刻的盘口」
  上也成立（lag_guard，可关）。只在前一个口径成立的记为「滞后假信号」，不下单。

快
  信号成立的那个回调里直接把下单任务建好，行情循环马上让出事件循环，请求随即写出（信号到发出实测中位 0.4 毫秒，
  加上签名约 0.1～0.5 毫秒）。下单走专用的、一直热着的连接。
  信号到发单之间不查任何东西：要查的（深度、保证金、nonce、限频额度、行情是否新鲜）用的都是本地已有的数。
  exec_mode = hl_first（默认）：先发 Entropy，按它**实际成交了多少**再发 Lighter —— Entropy 没成交 / 只成交一部分
    都不会留下单腿。Lighter 那条腿晚发一个 Entropy 下单到确认的时间（实盘中位约 0.75 秒）。
  exec_mode = both：两条腿同时发。Entropy 没成交 / 只成交一部分就是单腿；紧限价开着时不生效。

Entropy 紧限价（tight，默认开）
  实盘 256 次开仓 + 210 次平仓拆开看：丢的价九成在 Entropy 那条腿（开仓平均 4.4～5.0bp、平仓 3.7～3.9bp），
  Lighter 只丢 0.2～0.6bp。原因是看到的 Entropy 价已经是 0.23 秒前的，单子到的时候它已经改价，宽限价照样成交在新价上。
  所以 Entropy 那张单的限价就定在信号那一刻看到的价（± hl_tol_bp）：价还在才成交；不在就不成交，这一单作废 ——
  没有仓位、没有手续费，Lighter 不发。开仓、平仓都这样；平仓作废 = 这一单原样留着，下次信号再试。
  Lighter 那条腿照旧用宽限价（slippage_bp）保证成交。「立即全平」两边都用宽限价。

单腿 = 异常 = 自己停
  发单前先在本地把会导致单腿的情况挡掉（_preflight）。发了之后只要两条腿的成交量对不上、或者有一条腿结果不明，
  立刻进入「异常停机」：不再开仓也不再平仓，不补单、不反向，读出两家真实持仓报给面板。
  人到交易所把两边处理成数量相等、方向相反（或都空仓），在面板点「重新核对」，脚本按真实持仓重新记账后才能再启动。
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Deque, Dict, List, Optional, Tuple

from .book import DIRECTIONS, LONG_HL, LONG_LT, LocalBook, make_quote, mid_basis_bp
from .brokers import HL, LT, REJECTED, UNFILLED, VENUE_NAMES, Broker, LegResult, VenuePosition, venue_qty
from .config import Settings
from .feeds import HyperliquidFeed, LighterFeed
from .markets import D, Pair
from .store import Store
from .strategy import EntryRules, EntryView, Mark, Position, entry_view, fill_entry_bp, mark_position

log = logging.getLogger("hedgebot.engine")

BEIJING = timezone(timedelta(hours=8))
DIRECTION_TEXT = {LONG_LT: "多 Lighter / 空 Entropy", LONG_HL: "多 Entropy / 空 Lighter"}
TAPE_LEVELS = 6

STOPPED, RUNNING, DRAINING, FLATTENING, HALTED = "stopped", "running", "draining", "flattening", "halted"
STATE_TEXT = {STOPPED: "已停止", RUNNING: "运行中", DRAINING: "有序退出中（只平不开）", FLATTENING: "正在全部平仓",
              HALTED: "异常停机"}


def beijing(ts: float) -> str:
    return datetime.fromtimestamp(ts, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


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


class RollingBasis:
    """最近 N 个中间价基差样本。median() 给热路径用（有缓存），summary() 给面板用。"""

    def __init__(self, size: int):
        self.values: Deque[float] = deque(maxlen=size)
        self._median: Optional[float] = None

    def resize(self, size: int) -> None:
        if size != self.values.maxlen:
            self.values = deque(self.values, maxlen=size)
            self._median = None

    def add(self, value: float) -> None:
        self.values.append(value)
        self._median = None

    @property
    def count(self) -> int:
        return len(self.values)

    def median(self) -> Optional[float]:
        if not self.values:
            return None
        if self._median is None:
            ordered = sorted(self.values)
            n = len(ordered)
            self._median = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0
        return self._median

    def summary(self) -> Dict[str, Any]:
        n = len(self.values)
        if not n:
            return {"count": 0}
        ordered = sorted(self.values)
        mean = sum(ordered) / n
        std = math.sqrt(sum((v - mean) ** 2 for v in ordered) / n)

        def pick(q: float) -> float:
            return ordered[min(n - 1, max(0, int(round(q * (n - 1)))))]

        return {"count": n, "median": round(self.median() or 0.0, 3), "p05": round(pick(0.05), 3),
                "p95": round(pick(0.95), 3), "std": round(std, 3)}


@dataclass
class Sym:
    pair: Pair
    basis: RollingBasis
    tape: Deque[Tuple[float, list, list]] = field(default_factory=deque)   # Lighter 盘口回看：(交易所毫秒, bids, asks)
    n_hl: int = 0
    n_lt: int = 0
    n_sync: int = 0
    last_sync_at: float = 0.0
    last_sample_at: float = 0.0
    last: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Plan:
    kind: str                 # open | close
    direction: str
    qty_hl: Decimal
    qty_lt: Decimal
    hl_buy: bool
    lt_buy: bool
    hl_limit: Decimal
    lt_limit: Decimal
    ref: float
    signal_ns: int
    skew_ms: float = 0.0
    reason: str = ""
    view: Optional[EntryView] = None
    normal_bp: Optional[float] = None
    lot: Optional[Position] = None
    mark: Optional[Mark] = None
    hl_sig: float = 0.0       # 信号那一刻这条腿按盘口能成交的价（紧限价就定在它上面；也用来算每条腿丢了多少）
    lt_sig: float = 0.0


# Hyperliquid 每张单至少 10 美元（数量 × 这张单自己的价），只减仓的平仓单也算。一单剩下不到这个数就单独平不掉。
SMALL_LOT_USD = 11.0


def leg_slip_bp(sig_px: float, fill_px: float, is_buy: bool) -> Optional[float]:
    """成交价比信号那一刻看到的价差多少 bp；正数 = 对我们更差。"""
    if not sig_px or not fill_px:
        return None
    return round(((fill_px - sig_px) if is_buy else (sig_px - fill_px)) / sig_px * 1e4, 3)


class Engine:
    def __init__(self, pairs: Dict[str, Pair], store: Store, settings: Settings):
        self.pairs = pairs
        self.store = store
        self.s = settings
        self.syms: Dict[str, Sym] = {s: Sym(pair=p, basis=RollingBasis(settings.baseline_samples))
                                     for s, p in pairs.items()}
        self.by_coin = {p.hl.coin: s for s, p in pairs.items()}
        self.by_market = {str(p.lt.market_id): s for s, p in pairs.items()}
        self.hl_feed = HyperliquidFeed([p.hl.coin for p in pairs.values()], self.on_update)
        self.lt_feed = LighterFeed([p.lt.market_id for p in pairs.values()], self.on_update)
        self.hl: Broker = Broker()
        self.lt: Broker = Broker()
        self.live = False
        self.connected = True              # 实盘：两家凭证验证通过、已经连上
        self.lag = LagEstimator()
        self.started_at = time.time()
        self.state = STOPPED
        self.desired = STOPPED             # 重启后要回到的状态
        self.halt_reason = ""
        self.lots: List[Position] = []
        self.busy = False
        self.cooldown_until = 0.0
        self.rejects = 0
        self.daily = {"date": "", "net_usd": 0.0, "cycles": 0}
        self.totals = self._zero_totals()
        self.recent: Deque[Dict[str, Any]] = deque(maxlen=80)
        self.alerts: Deque[Dict[str, Any]] = deque(maxlen=80)
        self.balances: Dict[str, Any] = {}
        self.real: Dict[str, Any] = {}     # 最近一次读到的两家真实持仓
        self.oi_capped: set = set()        # Entropy 上持仓量到上限的合约（不收新开仓）
        self.lt_no_trade: Dict[str, str] = {}   # Lighter 上现在停了的合约：开平都不发
        self.lt_no_open: Dict[str, str] = {}    # Lighter 上现在不收新开仓的合约
        self.calib: Deque[float] = deque(maxlen=3000)      # 最近的同步样本上「预计净利」较好的那个方向
        self.fire_ms: Deque[float] = deque(maxlen=200)
        self.counters = self._zero_counters()
        self.block_note = ""
        self.last_order: Dict[str, Any] = {}
        self.settle_scale = 1.0            # 等待时间的倍数（测试里设成 0）
        self._lt_connects = 0
        self._last_trade_at = 0.0
        self._stop = asyncio.Event()
        self._tasks: List[asyncio.Task] = []
        self._jobs: set = set()
        self._seq = 0

    @staticmethod
    def _zero_totals() -> Dict[str, Any]:
        return {"cycles": 0, "opens": 0, "net_usd": 0.0, "gross_usd": 0.0, "fee_usd": 0.0, "wins": 0,
                "volume_entropy_usd": 0.0, "volume_lighter_usd": 0.0, "misses": 0, "halts": 0}

    @staticmethod
    def _zero_counters() -> Dict[str, int]:
        return {"sync": 0, "signals": 0, "phantom": 0, "noalign": 0, "blocked": 0, "fired": 0}

    # ================================================================ 基本
    @property
    def mode(self) -> str:
        return "live" if self.live else "paper"

    @property
    def active(self) -> Optional[Sym]:
        return self.syms.get(self.s.symbol)

    def _state_file(self) -> str:
        return f"state-{self.mode}.json"

    def _books(self, sym: Sym) -> Tuple[Optional[LocalBook], Optional[LocalBook]]:
        return self.hl_feed.book(sym.pair.hl.coin), self.lt_feed.book(sym.pair.lt.market_id)

    def _ref_price(self, sym: Sym) -> float:
        hl_book, lt_book = self._books(sym)
        mids = [b.mid() for b in (hl_book, lt_book) if b is not None]
        mids = [m for m in mids if m]
        if mids:
            return sum(mids) / len(mids)
        return float(sym.pair.hl.mark_px or sym.pair.lt.last_px or 0.0)

    def _next_id(self, symbol: str) -> str:
        self._seq += 1
        return f"{time.strftime('%m%d%H%M%S', time.gmtime())}-{symbol}-{self._seq}"

    def _roll_day(self, now: float) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if self.daily["date"] != day:
            self.daily = {"date": day, "net_usd": 0.0, "cycles": 0}

    def _note(self, text: str, level: str = "info") -> None:
        (log.error if level == "error" else log.info)("%s", text)
        self.alerts.appendleft({"ts": time.time(), "at": beijing(time.time()), "level": level, "text": text})

    # ================================================================ 换券商 / 读写状态
    def set_brokers(self, hl: Broker, lt: Broker, live: bool, connected: bool = True) -> None:
        """换成纸面或实盘的下单通道，并读回那个模式上次留下的状态。只能在没有单子在途时调用。"""
        self.hl, self.lt, self.live, self.connected = hl, lt, live, connected
        self._load_state()

    def _load_state(self) -> None:
        raw = self.store.load_state(self._state_file())
        self.lots = []
        for item in raw.get("lots") or []:
            try:
                lot = Position.from_json(item)
            except (KeyError, ValueError, ArithmeticError, TypeError) as error:
                log.error("状态文件里有一单读不懂（%s），丢掉；实盘请点「重新核对」", error)
                continue
            if lot.symbol in self.syms:
                self.lots.append(lot)
        if self.lots:
            symbol = self.lots[0].symbol
            self.lots = [l for l in self.lots if l.symbol == symbol and l.direction == self.lots[0].direction]
            self.s.symbol = symbol
        self.totals = self._zero_totals()
        for key, value in (raw.get("totals") or {}).items():
            if key in self.totals and isinstance(value, (int, float)):
                self.totals[key] = value
        self._roll_day(time.time())
        saved = raw.get("daily") or {}
        if saved.get("date") == self.daily["date"]:
            self.daily.update({"net_usd": float(saved.get("net_usd") or 0), "cycles": int(saved.get("cycles") or 0)})
        self.halt_reason = str(raw.get("halt_reason") or "")
        self.desired = raw.get("desired") if raw.get("desired") in (RUNNING, DRAINING) else STOPPED
        self.state = HALTED if self.halt_reason else STOPPED
        self._seq = int(raw.get("seq") or 0)
        self.recent = deque(self.store.read_trades(limit=80)[::-1], maxlen=80)
        self.rejects = 0
        self.balances, self.real = {}, {}
        if not self.live:      # 纸面：把没平的纸面仓位放回模拟券商
            for broker, venue in ((self.hl, HL), (self.lt, LT)):
                reset, seed = getattr(broker, "reset", None), getattr(broker, "seed", None)
                if not reset or not seed:
                    continue
                reset()
                qty, value = self._lots_total(venue)
                if qty != 0:
                    seed(self.lots[0].symbol, qty, abs(value / float(qty)))

    def _lots_total(self, venue: str) -> Tuple[Decimal, float]:
        """这一家按脚本记录应有的带符号仓位，以及带符号的开仓额。"""
        qty, value = Decimal(0), 0.0
        for lot in self.lots:
            sign = Decimal(1) if (lot.direction == LONG_HL) == (venue == HL) else Decimal(-1)
            size = lot.qty_hl if venue == HL else lot.qty_lt
            qty += size * sign
            value += float(size * sign) * (lot.hl_px if venue == HL else lot.lt_px)
        return qty, value

    def save_state(self) -> None:
        state = {"saved_at": time.time(), "mode": self.mode, "symbol": self.s.symbol, "desired": self.desired,
                 "halt_reason": self.halt_reason, "seq": self._seq, "daily": self.daily, "totals": self.totals,
                 "lots": [lot.to_json() for lot in self.lots]}
        try:
            self.store.save_state(state, self._state_file())
        except OSError as error:
            log.error("状态落盘失败：%s", error)

    # ================================================================ 行情回调（热路径）
    def on_update(self, venue: str, key: str) -> None:
        symbol = self.by_coin.get(key) if venue == HL else self.by_market.get(key)
        if symbol is None:
            return
        sym = self.syms[symbol]
        hl_book, lt_book = self._books(sym)
        active = symbol == self.s.symbol
        if venue == HL:
            sym.n_hl += 1
            if hl_book is not None:
                self.lag.add(hl_book.lag_ms)
        else:
            sym.n_lt += 1
            if active:
                if self._lt_connects != self.lt_feed.stats.connects:      # Lighter 重连过：旧的回看记录作废
                    self._lt_connects = self.lt_feed.stats.connects
                    sym.tape.clear()
                if lt_book is not None:
                    self._record_tape(sym, lt_book)
        if hl_book is None or lt_book is None:
            return
        skew_ns = abs(hl_book.recv_ns - lt_book.recv_ns)
        if skew_ns > self.s.sync_ms * 1e6:
            return
        sym.n_sync += 1
        if not active:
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
        while len(tape) >= 2 and tape[1][0] <= cutoff:     # 留住 cutoff 之前的最后一条
            tape.popleft()

    @staticmethod
    def _lt_book_at(sym: Sym, ts_ms: float) -> Optional[LocalBook]:
        """Lighter 在交易所时间 ts_ms 那一刻的盘口（顶部几档）。回看不到那么早 = None。"""
        tape = sym.tape
        if not tape or tape[0][0] > ts_ms:
            return None
        for row in reversed(tape):
            if row[0] <= ts_ms:
                book = LocalBook()
                book.replace(row[1], row[2])
                return book
        return None

    def _aligned_time_ms(self, hl_book: LocalBook, now_ms: float) -> float:
        """Entropy 这份盘口「确知有效」的最晚时刻：刚到的看它自己的时间戳；安静了一阵的看 现在 − 推送延迟 P90。"""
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

    @staticmethod
    def _depth(book: LocalBook, is_buy: bool, limit: float) -> float:
        side = book.asks if is_buy else book.bids
        if is_buy:
            return sum(size for price, size in side.items() if price <= limit)
        return sum(size for price, size in side.items() if price >= limit)

    def _on_synced(self, sym: Sym, hl_book: LocalBook, lt_book: LocalBook, skew_ms: float, signal_ns: int) -> None:
        now = time.time()
        s = self.s
        pair = sym.pair
        self.counters["sync"] += 1
        sym.last_sync_at = now
        hl_mid, lt_mid = hl_book.mid(), lt_book.mid()
        if hl_mid is None or lt_mid is None:
            return
        ref = (hl_mid + lt_mid) / 2.0
        normal_bp = sym.basis.median() if sym.basis.count >= s.baseline_samples else None
        qty = pair.common_qty(s.order_usd, ref)
        quote = make_quote(hl_book, lt_book, float(qty)) if qty is not None else None
        fees_bp = pair.fee_round_trip_bp
        rules = EntryRules(mode="auto", min_net_bp=s.profit_bp, require_positive_spread=False,
                           require_positive_net_to_zero=False, max_entry_bp=s.max_entry_bp)
        views = [entry_view(quote, d, fees_bp, normal_bp, rules) for d in DIRECTIONS] if quote else []
        sym.last = {
            "ts": now, "skew_ms": round(skew_ms, 2), "hl_bid": hl_book.best_bid(), "hl_ask": hl_book.best_ask(),
            "lt_bid": lt_book.best_bid(), "lt_ask": lt_book.best_ask(),
            "basis_bp": round((hl_mid - lt_mid) / ref * 1e4, 3), "normal_bp": normal_bp,
            "qty": str(qty) if qty is not None else None, "fees_bp": round(fees_bp, 3),
            "views": [v.view() for v in views],
            "note": "" if quote else ("单笔金额不够这个币的最小下单量" if qty is None else "盘口深度不够这笔金额"),
        }
        if views and normal_bp is not None:
            self.calib.append(max(v.net_normal_bp for v in views if v.net_normal_bp is not None))
        self._maybe_sample(sym, hl_book, lt_book, quote, normal_bp, fees_bp, skew_ms, now)

        if self.busy or self.state not in (RUNNING, DRAINING) or now < self.cooldown_until:
            return
        self._merge_small_lots(ref)
        lots = self.lots
        fee_hl, fee_lt = float(pair.fee_hl), float(pair.fee_lt)
        # ---- 能不能平一单：挑现在平掉最赚的那一单 ----
        close_lot: Optional[Position] = None
        close_mark: Optional[Mark] = None
        close_reason = "take_profit"
        close_excess = 0.0
        best: Optional[Position] = None
        best_mark: Optional[Mark] = None
        if lots:
            best = max(lots, key=lambda lot: lot.fill_entry_bp)
            best_quote = make_quote(hl_book, lt_book, best.max_qty) if best.max_qty > 0 else None
            if best_quote is not None:
                best_mark = mark_position(best, best_quote, fee_hl, fee_lt)
                sym.last["close_mark"] = best_mark.view()
                if best.extra.get("unclosable"):        # 不到交易所最小下单额：等并进下一单，不去碰它
                    best = best_mark = None
                elif best_mark.net_bp >= s.profit_bp:
                    close_lot, close_mark = best, best_mark
                    close_excess = best_mark.net_bp - s.profit_bp
        # ---- 能不能再开一单；手里有单时，反方向的信号 = 平掉一单（两家都是净持仓，反向开仓本来就是平仓） ----
        open_view: Optional[EntryView] = None
        reverse_view: Optional[EntryView] = None
        held = lots[0].direction if lots else None
        good = [v for v in views if v.ok] if views and normal_bp is not None else []
        if self.state == RUNNING and len(lots) < s.max_units:
            same = [v for v in good if held is None or v.direction == held]
            if same:
                open_view = max(same, key=lambda v: v.excess_bp)
        if s.two_way and held is not None and close_lot is None and best is not None and best_mark is not None:
            against = [v for v in good if v.direction != held]
            if against:                     # 这一单自己还没到门槛，但反方向的信号达标了：照信号走，平掉最不亏的那一单
                reverse_view = against[0]
                close_lot, close_mark, close_reason = best, best_mark, "reverse_signal"
                close_excess = reverse_view.excess_bp
        if open_view is None and close_lot is None:
            return
        self.counters["signals"] += 1
        aligned_book: Optional[LocalBook] = None
        if s.lag_guard:
            aligned_book = self._lt_book_at(sym, self._aligned_time_ms(hl_book, now * 1000))
            if aligned_book is None:        # Lighter 的回看记录还够不到那个时刻（刚启动 / 刚重连）：没法核对，这次不下单
                self.counters["noalign"] += 1
                return
        order = []
        if close_lot is not None and close_mark is not None:
            order.append(("close", close_excess))
        if open_view is not None:
            order.append(("open", open_view.excess_bp))
        order.sort(key=lambda item: item[1], reverse=True)      # 两个都成立：先做超出门槛多的那个
        for kind, _ in order:
            plan: Optional[Plan] = None
            if kind == "close":
                assert close_lot is not None
                if s.lag_guard:
                    aligned_quote = make_quote(hl_book, aligned_book, close_lot.max_qty)
                    if aligned_quote is None:
                        still = False
                    elif reverse_view is not None:      # 反方向信号平仓：对齐后那个信号也要成立
                        still = entry_view(aligned_quote, reverse_view.direction, fees_bp, normal_bp, rules).ok
                    else:
                        still = mark_position(close_lot, aligned_quote, fee_hl, fee_lt).net_bp >= s.profit_bp
                    if not still:
                        self.counters["phantom"] += 1
                        continue
                plan = self._close_plan(close_lot, hl_book, lt_book, close_reason, skew_ms, signal_ns, close_mark)
            else:
                assert open_view is not None and qty is not None and quote is not None
                if s.lag_guard:
                    aligned_quote = make_quote(hl_book, aligned_book, float(qty))
                    if aligned_quote is None or \
                            not entry_view(aligned_quote, open_view.direction, fees_bp, normal_bp, rules).ok:
                        self.counters["phantom"] += 1
                        continue
                blocked = self._open_blocked()
                if blocked:
                    self.block_note = blocked
                    continue
                plan = self._open_plan(open_view, qty, hl_book, lt_book, quote.ref, normal_bp, skew_ms, signal_ns)
            if plan is None:
                continue
            why = self._preflight(plan, hl_book, lt_book)
            if why:
                self.counters["blocked"] += 1
                self.block_note = why
                continue
            self.block_note = ""
            self._fire(plan)
            return

    def _merge_small_lots(self, ref_px: float) -> None:
        """不到 SMALL_LOT_USD 的一单（只成交一部分留下的零头）单独平不掉：并进另一单，以后一起平。

        「单」只是记账单位，两家交易所上本来就是合并的净持仓；并的时候成交记录也并过去，盈亏照实算在合并后的那一单上。
        """
        if len(self.lots) < 2 or ref_px <= 0:
            return
        for small in list(self.lots):
            if small not in self.lots or small.max_qty * ref_px >= SMALL_LOT_USD:
                continue
            others = [lot for lot in self.lots if lot is not small and lot.direction == small.direction]
            if not others:
                continue
            self._merge_lot(small, others[-1])

    def _merge_lot(self, small: Position, into: Position) -> None:
        hl_qty, lt_qty = into.qty_hl + small.qty_hl, into.qty_lt + small.qty_lt
        weight_small, weight_into = small.max_qty, into.max_qty
        notional_before = into.notional
        if hl_qty > 0:
            into.hl_px = (into.hl_px * float(into.qty_hl) + small.hl_px * float(small.qty_hl)) / float(hl_qty)
        if lt_qty > 0:
            into.lt_px = (into.lt_px * float(into.qty_lt) + small.lt_px * float(small.qty_lt)) / float(lt_qty)
        if weight_small + weight_into > 0:
            into.signal_entry_bp = (into.signal_entry_bp * weight_into + small.signal_entry_bp * weight_small) \
                / (weight_small + weight_into)
        into.qty_hl, into.qty_lt = hl_qty, lt_qty
        into.fill_entry_bp = fill_entry_bp(into.direction, into.hl_px, into.lt_px)
        into.open_fee_usd += small.open_fee_usd
        into.fee_estimated = into.fee_estimated or small.fee_estimated
        into.adopted = into.adopted or small.adopted
        extra, other = into.extra, small.extra
        extra.setdefault("legs", []).extend(other.get("legs") or [])
        extra["open_notional"] = (float(extra.get("open_notional") or 0.0) or notional_before) \
            + (float(other.get("open_notional") or 0.0) or small.notional)
        for key, own in (("open_qty_hl", into.qty_hl - small.qty_hl), ("open_qty_lt", into.qty_lt - small.qty_lt)):
            extra[key] = str(Decimal(str(extra.get(key) or own)) + Decimal(str(other.get(key) or "0")))
        extra.pop("unclosable", None)
        extra["merged"] = list(extra.get("merged") or []) + [small.id]
        self.lots.remove(small)
        self.store.event("merge", symbol=into.symbol, small=small.id, into=into.id, qty_hl=str(small.qty_hl),
                         qty_lt=str(small.qty_lt))
        log.info("%s：%s 只剩 %s（不到交易所 10 美元的最小下单额），并进 %s 一起平", into.symbol, small.id, small.qty_hl,
                 into.id)

    def _tight(self, reason: str = "") -> bool:
        """这一单的 Entropy 腿用不用紧限价。「立即全平」一定要平掉，不用。"""
        return bool(self.s.tight) and reason != "flatten"

    def _hl_slip(self, reason: str = "") -> float:
        return self.s.hl_tol_bp if self._tight(reason) else self.s.slippage_bp

    def _both_legs(self, reason: str = "") -> bool:
        """两条腿同时发：紧限价下 Entropy 经常不成交，同时发会留下 Lighter 单腿，所以只能先 Entropy。"""
        return self.s.exec_mode == "both" and not self._tight(reason)

    def _open_plan(self, view: EntryView, qty: Decimal, hl_book: LocalBook, lt_book: LocalBook, ref: float,
                   normal_bp: Optional[float], skew_ms: float, signal_ns: int) -> Optional[Plan]:
        hl_buy = view.direction == LONG_HL
        lt_buy = view.direction == LONG_LT
        hl_limit = self._limit(hl_book, hl_buy, float(qty), self._hl_slip())
        lt_limit = self._limit(lt_book, lt_buy, float(qty), self.s.slippage_bp)
        hl_sig = self._limit(hl_book, hl_buy, float(qty), 0.0)
        lt_sig = self._limit(lt_book, lt_buy, float(qty), 0.0)
        if hl_limit is None or lt_limit is None or hl_sig is None or lt_sig is None:
            return None
        return Plan(kind="open", direction=view.direction, qty_hl=qty, qty_lt=qty, hl_buy=hl_buy, lt_buy=lt_buy,
                    hl_limit=hl_limit, lt_limit=lt_limit, ref=ref, signal_ns=signal_ns, skew_ms=skew_ms,
                    view=view, normal_bp=normal_bp, hl_sig=float(hl_sig), lt_sig=float(lt_sig))

    def _close_plan(self, lot: Position, hl_book: LocalBook, lt_book: LocalBook, reason: str, skew_ms: float,
                    signal_ns: int, mark: Optional[Mark]) -> Optional[Plan]:
        if lot.qty_hl <= 0 or lot.qty_lt <= 0:
            return None
        hl_buy = lot.direction == LONG_LT       # Entropy 腿是空 → 买回
        lt_buy = lot.direction == LONG_HL
        hl_limit = self._limit(hl_book, hl_buy, float(lot.qty_hl), self._hl_slip(reason))
        lt_limit = self._limit(lt_book, lt_buy, float(lot.qty_lt), self.s.slippage_bp)
        hl_sig = self._limit(hl_book, hl_buy, float(lot.qty_hl), 0.0)
        lt_sig = self._limit(lt_book, lt_buy, float(lot.qty_lt), 0.0)
        hl_mid, lt_mid = hl_book.mid(), lt_book.mid()
        if hl_limit is None or lt_limit is None or hl_sig is None or lt_sig is None or hl_mid is None or lt_mid is None:
            return None
        return Plan(kind="close", direction=lot.direction, qty_hl=lot.qty_hl, qty_lt=lot.qty_lt, hl_buy=hl_buy,
                    lt_buy=lt_buy, hl_limit=hl_limit, lt_limit=lt_limit, ref=(hl_mid + lt_mid) / 2.0,
                    signal_ns=signal_ns, skew_ms=skew_ms, reason=reason, lot=lot, mark=mark,
                    hl_sig=float(hl_sig), lt_sig=float(lt_sig))

    # ================================================================ 发单前的本地检查（从源头挡单腿）
    def _margin_short(self) -> str:
        if not self.live or not self.balances or "error" in self.balances:
            return ""
        need = self.s.order_usd / max(1, self.s.leverage) * 1.2
        for name, key in (("Entropy", "entropy"), ("Lighter", "lighter")):
            available = (self.balances.get(key) or {}).get("available")
            if available is not None and available < need:
                return f"{name} 可用保证金 {available:.2f} 不够再开一单（要约 {need:.2f}）"
        return ""

    def _open_blocked(self) -> str:
        """不看盘口也知道现在不该开的原因（都是本地已有的数，不发任何请求）。"""
        s = self.s
        limit = s.max_daily_loss_usd
        if limit > 0 and self.daily["net_usd"] <= -limit:
            return f"今天（UTC）已实现亏损 {self.daily['net_usd']:.2f} 美元，到上限 {limit:g} 了，只平不开"
        sym = self.active
        if sym is not None and sym.pair.hl.coin in self.oi_capped:
            return "Entropy 这个合约的总持仓量到上限了，交易所不收新开仓单"
        if sym is not None and sym.pair.symbol in self.lt_no_open:
            return self.lt_no_open[sym.pair.symbol]
        if self.live and not self.connected:
            return "实盘没连上"
        return self._margin_short()

    def opening_blocked(self) -> str:
        """给面板看的：现在为什么不开仓。能开返回空串。"""
        if self.state != RUNNING:
            return STATE_TEXT[self.state]
        sym = self.active
        if sym is None:
            return "没选币种"
        if sym.basis.count < self.s.baseline_samples:
            return f"正在采集基准样本 {sym.basis.count}/{self.s.baseline_samples}，够了自动开始"
        if len(self.lots) >= self.s.max_units:
            return f"已经 {len(self.lots)} 单，到上限了，只平不开"
        return self.lt_no_trade.get(sym.pair.symbol) or self._open_blocked()

    def _preflight(self, plan: Plan, hl_book: LocalBook, lt_book: LocalBook) -> str:
        stopped = self.lt_no_trade.get(plan.lot.symbol if plan.lot else self.s.symbol)
        if stopped:
            return stopped + "，不发单"
        now_ns = time.monotonic_ns()
        for name, feed in (("Entropy", self.hl_feed), ("Lighter", self.lt_feed)):
            last = feed.stats.last_msg_ns
            if not last or (now_ns - last) / 1e9 > 6.0:
                return f"{name} 行情超过 6 秒没动静，不发单"
        factor = self.s.depth_factor
        if self._depth(hl_book, plan.hl_buy, float(plan.hl_limit)) < float(plan.qty_hl) * factor:
            return "Entropy 盘口这一档的量不够（要 ≥ 下单量 × 深度倍数），不发单"
        if self._depth(lt_book, plan.lt_buy, float(plan.lt_limit)) < float(plan.qty_lt) * factor:
            return "Lighter 限价以内的深度不够，不发单"
        for broker in (self.hl, self.lt):
            why = broker.why_not_ready()
            if why:
                return why + "，不发单"
        return ""

    # ================================================================ 发单
    def _launch(self, plan: Plan) -> Tuple[asyncio.Future, Optional[asyncio.Future], float]:
        pair = self.syms[plan.lot.symbol if plan.lot else self.s.symbol].pair
        reduce_only = plan.kind == "close"
        t_hl = asyncio.ensure_future(self.hl.place_ioc(pair, plan.hl_buy, plan.qty_hl, plan.hl_limit, reduce_only))
        t_lt = None
        if self._both_legs(plan.reason):
            t_lt = asyncio.ensure_future(self.lt.place_ioc(pair, plan.lt_buy, plan.qty_lt, plan.lt_limit, reduce_only))
        fire_ms = (time.monotonic_ns() - plan.signal_ns) / 1e6 if plan.signal_ns else 0.0
        return t_hl, t_lt, fire_ms

    def _fire(self, plan: Plan) -> None:
        """信号成立：立刻把两张单的任务建好（行情循环随即让出事件循环，请求马上写出），收尾放到后面。"""
        self.busy = True
        self.counters["fired"] += 1
        t_hl, t_lt, fire_ms = self._launch(plan)
        self.fire_ms.append(fire_ms)
        job = asyncio.ensure_future(self._finish(plan, t_hl, t_lt, fire_ms))
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    async def _execute(self, plan: Plan) -> None:
        self.busy = True
        t_hl, t_lt, fire_ms = self._launch(plan)
        await self._finish(plan, t_hl, t_lt, fire_ms)

    async def _second_leg(self, pair: Pair, plan: Plan, qty: Decimal) -> LegResult:
        if qty <= 0:
            return LegResult(venue=LT, status=UNFILLED, is_buy=plan.lt_buy, req_qty=Decimal(0),
                             detail="Entropy 成交量不够 Lighter 的最小步长，没有发")
        book = self.lt_feed.book(pair.lt.market_id)
        limit = self._limit(book, plan.lt_buy, float(qty), self.s.slippage_bp) \
            if book is not None and book.top() is not None else None
        return await self.lt.place_ioc(pair, plan.lt_buy, qty, limit or plan.lt_limit, plan.kind == "close")

    async def _finish(self, plan: Plan, t_hl: asyncio.Future, t_lt: Optional[asyncio.Future], fire_ms: float) -> None:
        pair = self.syms[plan.lot.symbol if plan.lot else self.s.symbol].pair
        legs: List[LegResult] = []
        try:
            if t_lt is None:          # hl_first：Entropy 成交了，再按它的实际成交量发 Lighter
                hl_res = await t_hl
                legs.append(hl_res)
                self.lt.hint_elapsed(hl_res.done_ms)
                if hl_res.definitive and hl_res.filled_qty > 0:
                    want = plan.qty_lt if hl_res.filled_qty >= plan.qty_hl \
                        else min(plan.qty_lt, venue_qty(pair, LT, hl_res.filled_qty))
                    legs.append(await self._second_leg(pair, plan, want))
            else:
                results = await asyncio.gather(t_hl, t_lt, return_exceptions=True)
                for result in results:
                    if isinstance(result, LegResult):
                        legs.append(result)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            await self._settle(plan, pair, legs, fire_ms)
        except Exception as error:  # noqa: BLE001
            log.exception("%s 下单流程出错", pair.symbol)
            await self._halt(f"下单流程里程序出错（{type(error).__name__}），两家的成交情况不确定", pair,
                             [self._leg_dict(pair, leg, plan.kind) for leg in legs])
        finally:
            self.busy = False
            self._last_trade_at = time.time()
            self.cooldown_until = max(self.cooldown_until, time.time() + self.s.cooldown_ms / 1000.0)
            self.save_state()
            for broker in (self.hl, self.lt):       # nonce 要是脏了，现在就读好，别拖到下一单
                task = asyncio.ensure_future(broker.freshen())
                self._jobs.add(task)
                task.add_done_callback(self._jobs.discard)

    def _leg_dict(self, pair: Pair, leg: LegResult, stage: str) -> Dict[str, Any]:
        fee, estimated = leg.fee_usd, False
        if fee is None:
            fee = float(pair.fee_hl if leg.venue == HL else pair.fee_lt) * leg.notional
            estimated = self.live and leg.filled_qty > 0 and fee > 0
        return {"v": leg.venue, "buy": leg.is_buy, "qty": str(leg.filled_qty), "req": str(leg.req_qty),
                "px": leg.avg_px, "fee": fee, "est": estimated, "stage": stage, "status": leg.status,
                "oid": leg.order_id, "sent_ms": leg.sent_wall_ms, "send_ms": round(leg.send_ms, 2),
                "done_ms": round(leg.done_ms, 1), "limit": str(leg.limit_px) if leg.limit_px is not None else None,
                "detail": leg.detail}

    @staticmethod
    def _fills_text(dicts: List[Dict[str, Any]]) -> str:
        return "；".join(
            f"{VENUE_NAMES[d['v']]} {'买' if d['buy'] else '卖'} 成交 {d['qty']}/{d.get('req', '?')}"
            f"{'@%.6g' % d['px'] if d.get('px') else ''}（{d['status']}{'：' + d['detail'] if d.get('detail') else ''}）"
            for d in dicts) or "没有发出任何单"

    async def _settle(self, plan: Plan, pair: Pair, legs: List[LegResult], fire_ms: float) -> None:
        dicts = [self._leg_dict(pair, leg, plan.kind) for leg in legs]
        hl_f = sum((l.filled_qty for l in legs if l.venue == HL), Decimal(0))
        lt_f = sum((l.filled_qty for l in legs if l.venue == LT), Decimal(0))
        self.totals["volume_entropy_usd"] += sum(l.notional for l in legs if l.venue == HL)
        self.totals["volume_lighter_usd"] += sum(l.notional for l in legs if l.venue == LT)
        self.last_order = {"at": beijing(time.time()), "kind": plan.kind, "fire_ms": round(fire_ms, 2),
                           "skew_ms": round(plan.skew_ms, 2), "legs": dicts}
        self.store.event("order", symbol=pair.symbol, action=plan.kind, direction=plan.direction, reason=plan.reason,
                         fire_ms=round(fire_ms, 2), skew_ms=round(plan.skew_ms, 2),
                         exec_mode="both" if self._both_legs(plan.reason) else "hl_first", tight=self._tight(plan.reason),
                         sig={"hl": plan.hl_sig, "lt": plan.lt_sig},
                         signal=plan.view.view() if plan.view else None, mark=plan.mark.view() if plan.mark else None,
                         normal_bp=plan.normal_bp, hl_lag_p50=round(self.lag.p50), legs=dicts)
        if plan.kind == "close" and plan.lot is not None:
            self._apply_close_fills(plan.lot, hl_f, lt_f, dicts, plan)
        if any(not leg.definitive for leg in legs):
            await self._halt("有一条腿结果不明（超时 / 应答读不懂），不知道成交了没有", pair, dicts)
            return
        if hl_f == 0 and lt_f == 0:
            self.totals["misses"] += 1
            rejected = [d for d in dicts if d["status"] == REJECTED]
            if plan.kind == "close" and plan.lot is not None \
                    and any("minimum value" in str(d.get("detail") or "").lower() for d in rejected):
                # 这一单太小，交易所不收（不是出了事）：不算连续被拒、不停机，标出来不再去碰，等并进下一单
                plan.lot.extra["unclosable"] = True
                self.cooldown_until = time.time() + 5
                self._note(f"{pair.symbol} 有一单只剩 {plan.lot.qty_hl}，不到交易所 10 美元的最小下单额，单独平不掉。两边还对冲着。"
                           "下一次同方向开仓时会自动并进新的一单一起平；想现在清掉，到两家交易所手动平掉，再点「重新核对」。",
                           "error")
            elif rejected:
                self.rejects += 1
                self.cooldown_until = time.time() + 15
                detail = "；".join(f"{VENUE_NAMES[d['v']]}：{d['detail']}" for d in rejected)
                if self.rejects >= self.s.max_rejects:
                    await self._halt(f"连续 {self.rejects} 次下单被交易所拒绝（两边都没成交，没有留下仓位）：{detail}",
                                     pair, dicts)
                else:
                    self._note(f"下单被拒（两边都没成交，没有留下仓位）：{detail}", "error")
            else:
                log.info("%s %s：%s，什么都没发生", pair.symbol, "开仓" if plan.kind == "open" else "平仓",
                         "Entropy 按信号价没成交，这一单作废" if self._tight(plan.reason) else "两条腿都没成交")
            return
        self.rejects = 0
        dust = self.s.dust_usd
        if plan.kind == "open":
            if hl_f > 0 and lt_f > 0 and abs(float(hl_f - lt_f)) * plan.ref <= dust:
                self._add_lot(plan, pair, legs, dicts, hl_f, lt_f, fire_ms)
            else:
                await self._halt(f"开仓单腿：Entropy 成交 {hl_f}，Lighter 成交 {lt_f}", pair, dicts)
            return
        lot = plan.lot
        assert lot is not None
        if lot.qty_hl <= 0 and lot.qty_lt <= 0:
            self._record_cycle(pair, lot, plan.reason)
        elif lot.qty_hl > 0 and lot.qty_lt > 0 and abs(float(lot.qty_hl - lot.qty_lt)) * plan.ref <= dust:
            log.warning("%s 这一单只平掉一部分（Entropy 平 %s、Lighter 平 %s），剩下的两腿还对冲着，下次接着平",
                        pair.symbol, hl_f, lt_f)
        else:
            await self._halt(f"平仓单腿：Entropy 平了 {hl_f}，Lighter 平了 {lt_f}", pair, dicts)

    def _add_lot(self, plan: Plan, pair: Pair, legs: List[LegResult], dicts: List[Dict[str, Any]],
                 hl_f: Decimal, lt_f: Decimal, fire_ms: float) -> None:
        hl_value = sum(l.notional for l in legs if l.venue == HL)
        lt_value = sum(l.notional for l in legs if l.venue == LT)
        hl_px, lt_px = hl_value / float(hl_f), lt_value / float(lt_f)
        fill_bp = fill_entry_bp(plan.direction, hl_px, lt_px)
        view = plan.view
        hl_leg = next(l for l in legs if l.venue == HL)
        lt_leg = next(l for l in legs if l.venue == LT)
        lot = Position(
            id=self._next_id(pair.symbol), symbol=pair.symbol, direction=plan.direction, qty_hl=hl_f, qty_lt=lt_f,
            hl_px=hl_px, lt_px=lt_px, open_fee_usd=sum(float(d["fee"] or 0) for d in dicts), opened_at=time.time(),
            mode=self.mode, signal_entry_bp=view.entry_bp if view else fill_bp, fill_entry_bp=fill_bp,
            normal_bp=plan.normal_bp, net_normal_bp=view.net_normal_bp if view else None,
            fee_estimated=any(d["est"] for d in dicts),
            extra={"legs": dicts, "open_skew_ms": round(plan.skew_ms, 2), "open_fire_ms": round(fire_ms, 2),
                   "open_hl_ms": round(hl_leg.done_ms, 1), "open_lt_ms": round(lt_leg.done_ms, 1),
                   "open_qty_hl": str(hl_f), "open_qty_lt": str(lt_f),
                   "open_notional": (hl_value + lt_value) / 2.0,
                   "open_hl_slip_bp": leg_slip_bp(plan.hl_sig, hl_px, plan.hl_buy),
                   "open_lt_slip_bp": leg_slip_bp(plan.lt_sig, lt_px, plan.lt_buy)})
        self.lots.append(lot)
        self.totals["opens"] += 1
        for key in ("entropy", "lighter"):          # 余额 20 秒才读一次：这一单占掉的保证金先在本地扣掉，别等读数
            side = self.balances.get(key) if isinstance(self.balances, dict) else None
            if isinstance(side, dict) and side.get("available") is not None:
                side["available"] -= lot.notional / max(1, self.s.leverage)
        log.info("开一单 %s %s 数量 %s（现在 %d/%d 单）：发现价差 %.2fbp → 实际成交价差 %.2fbp（损耗 %.2fbp）；"
                 "信号到发单 %.2fms；Entropy %s@%.6g %.0fms，Lighter %s@%.6g %.0fms",
                 pair.symbol, DIRECTION_TEXT[plan.direction], hl_f, len(self.lots), self.s.max_units,
                 lot.signal_entry_bp, fill_bp, lot.signal_entry_bp - fill_bp, fire_ms,
                 "买" if plan.hl_buy else "卖", hl_px, hl_leg.done_ms, "买" if plan.lt_buy else "卖", lt_px,
                 lt_leg.done_ms)

    def _apply_close_fills(self, lot: Position, hl_f: Decimal, lt_f: Decimal, dicts: List[Dict[str, Any]],
                           plan: Plan) -> None:
        # 没成交的腿不进这一单的记录（紧限价下作废是常态，完整记录在 events.jsonl 里）
        lot.extra.setdefault("legs", []).extend(d for d in dicts if Decimal(str(d.get("qty") or "0")) > 0)
        before = lot.max_qty
        lot.qty_hl = max(lot.qty_hl - hl_f, Decimal(0))
        lot.qty_lt = max(lot.qty_lt - lt_f, Decimal(0))
        if before > 0:
            lot.open_fee_usd *= lot.max_qty / before
        hl_leg = next((d for d in dicts if d["v"] == HL), None)
        lt_leg = next((d for d in dicts if d["v"] == LT), None)
        lot.extra["close_hl_ms"] = hl_leg["done_ms"] if hl_leg else ""
        lot.extra["close_lt_ms"] = lt_leg["done_ms"] if lt_leg else ""
        lot.extra["close_signal_net_bp"] = plan.mark.net_bp if plan.mark else None
        if hl_f > 0 and hl_leg and hl_leg.get("px"):
            lot.extra["close_hl_slip_bp"] = leg_slip_bp(plan.hl_sig, float(hl_leg["px"]), plan.hl_buy)
        if lt_f > 0 and lt_leg and lt_leg.get("px"):
            lot.extra["close_lt_slip_bp"] = leg_slip_bp(plan.lt_sig, float(lt_leg["px"]), plan.lt_buy)

    @staticmethod
    def _cashflow(legs: List[Dict[str, Any]]) -> Tuple[float, float, bool, Dict[str, Decimal]]:
        """这一单所有成交的现金流：(价差盈亏, 手续费, 手续费里有没有估的, 各家净持仓)。"""
        gross, fees, estimated = 0.0, 0.0, False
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

    def _record_cycle(self, pair: Pair, lot: Position, reason: str) -> None:
        """一单两边都平完了：按它全部成交的现金流记一行。"""
        if lot in self.lots:
            self.lots.remove(lot)
        now = time.time()
        legs = lot.extra.get("legs") or []
        gross, fees, estimated, net = self._cashflow(legs)
        flat = net[HL] == 0 and net[LT] == 0
        net_usd = gross - fees
        notional = float(lot.extra.get("open_notional") or 0.0) or 1.0

        def close_px(venue: str) -> Any:
            rows = [d for d in legs if d["v"] == venue and d["stage"] == "close" and d.get("px")
                    and Decimal(str(d["qty"])) > 0]
            qty = sum(float(d["qty"]) for d in rows)
            return round(sum(float(d["qty"]) * float(d["px"]) for d in rows) / qty, 8) if qty else ""

        extra = lot.extra
        row = {
            "id": lot.id, "mode": self.mode, "symbol": pair.symbol, "direction": lot.direction,
            "opened_at": beijing(lot.opened_at), "closed_at": beijing(now), "hold_sec": round(now - lot.opened_at, 1),
            "qty_hl": extra.get("open_qty_hl", ""), "qty_lt": extra.get("open_qty_lt", ""),
            "notional_usd": round(notional, 4), "signal_entry_bp": round(lot.signal_entry_bp, 3),
            "fill_entry_bp": round(lot.fill_entry_bp, 3),
            "open_slip_bp": "" if lot.adopted else round(lot.signal_entry_bp - lot.fill_entry_bp, 3),
            "normal_bp": "" if lot.normal_bp is None else round(lot.normal_bp, 3),
            "net_normal_bp_at_open": "" if lot.net_normal_bp is None else round(lot.net_normal_bp, 3),
            "hl_open_px": lot.hl_px, "lt_open_px": lot.lt_px, "hl_close_px": close_px(HL), "lt_close_px": close_px(LT),
            "signal_close_net_bp": "" if extra.get("close_signal_net_bp") is None
            else round(extra["close_signal_net_bp"], 3),
            "gross_usd": round(gross, 6), "fee_usd": round(fees, 6), "net_usd": round(net_usd, 6),
            "net_bp": round(net_usd / notional * 1e4, 3), "fee_estimated": int(estimated), "close_reason": reason,
            "open_skew_ms": extra.get("open_skew_ms", ""), "open_fire_ms": extra.get("open_fire_ms", ""),
            "open_hl_ms": extra.get("open_hl_ms", ""), "open_lt_ms": extra.get("open_lt_ms", ""),
            "close_hl_ms": extra.get("close_hl_ms", ""), "close_lt_ms": extra.get("close_lt_ms", ""),
            "note": ("" if flat else "现金流两边没归零，盈亏数不可信") + ("接管的仓位，开仓价是交易所均价" if lot.adopted else ""),
            **{key: "" if extra.get(key) is None else extra[key]
               for key in ("open_hl_slip_bp", "open_lt_slip_bp", "close_hl_slip_bp", "close_lt_slip_bp")},
        }
        try:
            self.store.trade(row)
        except OSError as error:
            log.error("写 trades.csv 失败：%s", error)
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
        log.info("平一单 %s（%s，还剩 %d 单）：持有 %.0f 秒，价差盈亏 %+.4f 美元，手续费 %.4f%s，净 %+.4f 美元（%+.2fbp）",
                 pair.symbol, reason, len(self.lots), now - lot.opened_at, gross, fees,
                 "（含估算）" if estimated else "", net_usd, net_usd / notional * 1e4)
        if self.state == DRAINING and not self.lots:
            self.state = self.desired = STOPPED
            self._note("有序退出完成：仓位全部平掉了，已停止")

    # ================================================================ 异常停机 / 重新核对
    @staticmethod
    def _describe(venue: str, position: Optional[VenuePosition]) -> str:
        if position is None or position.qty == 0:
            return f"{VENUE_NAMES[venue]} 空仓"
        return f"{VENUE_NAMES[venue]} {'多' if position.qty > 0 else '空'} {abs(position.qty)} @{position.entry_px:.6g}"

    async def _read_positions(self) -> Tuple[Dict[str, VenuePosition], Dict[str, VenuePosition]]:
        hl_pos, lt_pos = await asyncio.gather(self.hl.positions(), self.lt.positions())
        return hl_pos, lt_pos

    def _set_real(self, hl_pos: Dict[str, VenuePosition], lt_pos: Dict[str, VenuePosition]) -> None:
        symbol = self.s.symbol
        a, b = hl_pos.get(symbol), lt_pos.get(symbol)
        others = sorted((set(hl_pos) | set(lt_pos)) - {symbol})
        self.real = {
            "ts": time.time(), "at": beijing(time.time()), "symbol": symbol,
            "hl": str(a.qty) if a else "0", "lt": str(b.qty) if b else "0",
            "hl_px": a.entry_px if a else None, "lt_px": b.entry_px if b else None,
            "text": f"{self._describe(HL, a)}；{self._describe(LT, b)}",
            "others": [{"symbol": o, "text": f"{self._describe(HL, hl_pos.get(o))}；{self._describe(LT, lt_pos.get(o))}"}
                       for o in others],
        }

    async def _halt(self, reason: str, pair: Pair, dicts: List[Dict[str, Any]]) -> None:
        """异常：整个脚本停下（不开、不平、不补、不反向），读出两家真实持仓报出来，等人处理后点「重新核对」。"""
        self.state = HALTED
        self.desired = STOPPED
        self.halt_reason = reason
        self.totals["halts"] += 1
        real = "真实持仓没读到"
        try:
            await asyncio.sleep(1.0 * self.settle_scale)
            self._set_real(*await self._read_positions())
            real = self.real["text"]
        except Exception as error:  # noqa: BLE001
            real = f"读取失败（{type(error).__name__}）"
        self.halt_reason = f"{reason}。停机时读到的两家真实持仓：{real}"
        text = (f"【异常停机】{reason}。各腿：{self._fills_text(dicts)}。两家真实持仓：{real}。"
                f"脚本已经自己停下（不再开仓也不再平仓）。请到交易所把 {pair.symbol} 两边处理成数量相等、方向相反"
                "（或都空仓），再回面板点「重新核对」。")
        self._note(text, "error")
        self.store.event("halt", symbol=pair.symbol, reason=reason, real=real, legs=dicts)
        self.save_state()

    def _rebuild_lots(self, pair: Pair, direction: str, qty_hl: Decimal, qty_lt: Decimal, hl_px: float,
                      lt_px: float) -> List[Position]:
        """按交易所上的真实持仓重新记账：切成若干单，开仓价用交易所给的持仓均价。"""
        ref = (hl_px + lt_px) / 2.0 if hl_px and lt_px else (hl_px or lt_px)
        unit = pair.common_qty(self.s.order_usd, ref) if ref else None
        count = 1
        if unit is not None and unit > 0:
            count = max(1, int((max(qty_hl, qty_lt) / unit).to_integral_value(rounding=ROUND_HALF_UP)))
        lots: List[Position] = []
        left_hl, left_lt = qty_hl, qty_lt
        now = time.time()
        for index in range(count):
            last = index == count - 1
            part_hl = left_hl if last or unit is None else min(unit, left_hl)
            part_lt = left_lt if last or unit is None else min(unit, left_lt)
            left_hl -= part_hl
            left_lt -= part_lt
            if part_hl <= 0 or part_lt <= 0:
                continue
            fee_hl = float(pair.fee_hl) * float(part_hl) * hl_px
            fee_lt = float(pair.fee_lt) * float(part_lt) * lt_px
            legs = [{"v": HL, "buy": direction == LONG_HL, "qty": str(part_hl), "req": str(part_hl), "px": hl_px,
                     "fee": fee_hl, "est": True, "stage": "open", "status": "adopted", "oid": "", "sent_ms": 0},
                    {"v": LT, "buy": direction == LONG_LT, "qty": str(part_lt), "req": str(part_lt), "px": lt_px,
                     "fee": fee_lt, "est": True, "stage": "open", "status": "adopted", "oid": "", "sent_ms": 0}]
            entry = fill_entry_bp(direction, hl_px, lt_px)
            lots.append(Position(
                id=self._next_id(pair.symbol), symbol=pair.symbol, direction=direction, qty_hl=part_hl,
                qty_lt=part_lt, hl_px=hl_px, lt_px=lt_px, open_fee_usd=fee_hl + fee_lt, opened_at=now, mode=self.mode,
                signal_entry_bp=entry, fill_entry_bp=entry, adopted=True,
                extra={"legs": legs, "open_qty_hl": str(part_hl), "open_qty_lt": str(part_lt),
                       "open_notional": (hl_px * float(part_hl) + lt_px * float(part_lt)) / 2.0}))
        return lots

    async def recheck(self) -> str:
        """读两家真实持仓：都空 / 对冲 → 按真实持仓重新记账、解除异常停机；对不上 → 保持停机并说明。"""
        if self.busy:
            return "有单子在途，等几秒再点"
        if self.state not in (STOPPED, HALTED):
            return "正在运行，持仓一直在变，没法核对。先点「停止」，再点「重新核对」"
        sym = self.active
        if sym is None:
            return "还没选币种"
        pair = sym.pair
        symbol = pair.symbol
        try:
            first = await self._read_positions()
            await asyncio.sleep(1.0 * self.settle_scale)
            second = await self._read_positions()
        except Exception as error:  # noqa: BLE001
            return f"读不到两家的真实持仓（{type(error).__name__}：{str(error)[:120]}），稍后再点"
        self._set_real(*second)
        quantities = [[(p.get(symbol).qty if p.get(symbol) else Decimal(0)) for p in read] for read in (first, second)]
        text = self.real["text"]
        if quantities[0] != quantities[1]:
            return f"两家持仓还在变（隔 1 秒两次读数不一样）：{text}。等几秒再点一次。"
        qa, qb = quantities[1]
        a, b = second[0].get(symbol), second[1].get(symbol)
        if qa == 0 and qb == 0:
            dropped = len(self.lots)
            self.lots = []
            self._clear_halt()
            self.store.event("recheck", symbol=symbol, result="flat", dropped=dropped)
            return "核对通过：两边都是空仓。" + (f"原来记的 {dropped} 单已清掉。" if dropped else "") + "可以点「启动」了。"
        ref = (a.entry_px if a and a.entry_px else 0.0) or (b.entry_px if b and b.entry_px else 0.0) \
            or self._ref_price(sym)
        opposite = (qa > 0 > qb) or (qa < 0 < qb)
        if opposite and abs(float(abs(qa) - abs(qb))) * ref <= self.s.dust_usd:
            assert a is not None and b is not None
            direction = LONG_HL if qa > 0 else LONG_LT
            same = bool(self.lots) and self.lots[0].direction == direction \
                and self._lots_total(HL)[0] == qa and self._lots_total(LT)[0] == qb
            if not same:
                self.lots = self._rebuild_lots(pair, direction, abs(qa), abs(qb), a.entry_px or ref, b.entry_px or ref)
            self._clear_halt()
            self.store.event("recheck", symbol=symbol, result="hedged", lots=len(self.lots), rebuilt=not same)
            return (f"核对通过：{text}，两边对冲，按 {len(self.lots)} 单记账"
                    + ("" if same else "（按真实持仓重新记的，开仓价用交易所的持仓均价）") + "。可以点「启动」了。")
        self.state = HALTED
        self.desired = STOPPED
        if not self.halt_reason:
            self.halt_reason = "两边持仓不对冲"
        self.save_state()
        return (f"还没对上：{text}。请到交易所把 {symbol} 两边处理成数量相等、方向相反（或都空仓），再点一次「重新核对」。")

    def _clear_halt(self) -> None:
        self.halt_reason = ""
        self.state = self.desired = STOPPED
        self.rejects = 0
        self.save_state()

    # ================================================================ 面板上的按钮
    def set_symbol(self, symbol: str) -> str:
        """换币种。成功返回空串。"""
        if symbol == self.s.symbol:
            return ""
        if symbol and symbol not in self.syms:
            return "两家没有这个同名合约"
        if self.lots:
            return "手里还有仓位，不能换币种（先平掉）"
        if self.state != STOPPED or self.busy:
            return "先停止，再换币种"
        self.s.symbol = symbol
        for sym in self.syms.values():
            sym.tape.clear()
        self.calib.clear()
        self.counters = self._zero_counters()
        self.real = {}
        self.block_note = ""
        return ""

    async def start(self, target: str = RUNNING) -> str:
        if self.state == HALTED:
            return "异常停机中：先到交易所处理好两边的仓位，再点「重新核对」"
        if self.busy:
            return "有单子在途，等几秒再点"
        sym = self.active
        if sym is None:
            return "先选一个币种"
        pair = sym.pair
        if self.live and not self.connected:
            return "实盘还没连上：先在「账户」里保存并验证凭证"
        ref = self._ref_price(sym)
        if target == RUNNING and ref and self.s.order_usd < pair.min_order_usd(ref):
            return f"单笔金额太小：{pair.symbol} 两边都下得出去至少要 {pair.min_order_usd(ref):.0f} 美元"
        if target == DRAINING and not self.lots:
            self.state = self.desired = STOPPED
            return "手里没有仓位，不用退出"
        if self.live:
            results = await asyncio.gather(self.hl.prepare(pair, self.s.leverage),
                                           self.lt.prepare(pair, self.s.leverage), return_exceptions=True)
            errors = [str(r) for r in results if isinstance(r, BaseException)]
            if errors and not self.lots:
                return "没有启动：设置杠杆 / 保证金模式没成功（" + "；".join(errors)[:300] + "）"
            if errors:
                log.warning("设置杠杆没成功（已有仓位，继续）：%s", errors)
            message = await self.recheck()
            if self.state == HALTED:
                return message
            try:
                await self.refresh_account()
            except Exception:  # noqa: BLE001
                pass
            if target == DRAINING and not self.lots:
                return "核对后两边都是空仓，不用退出"
        self.state = self.desired = target
        self.rejects = 0
        self.store.event("start", symbol=pair.symbol, target=target, mode=self.mode, settings=self.s.to_dict())
        self.save_state()
        if target == DRAINING:
            return f"开始有序退出：不再开仓，{len(self.lots)} 单按利润门槛一单一单平，平完自动停"
        waiting = sym.basis.count < self.s.baseline_samples
        return "已启动" + (f"：先采集基准样本（{sym.basis.count}/{self.s.baseline_samples}），够了自动开始下单"
                           if waiting else "")

    def stop_trading(self) -> str:
        if self.state == HALTED:
            return "已经是异常停机状态"
        self.state = self.desired = STOPPED
        self.save_state()
        return f"已停止：不再开仓也不再平仓。手里的 {len(self.lots)} 单留着（两边对冲着）" if self.lots else "已停止"

    async def drain(self) -> str:
        if self.state == HALTED:
            return "异常停机中：先处理并点「重新核对」"
        if not self.lots:
            self.state = self.desired = STOPPED
            self.save_state()
            return "手里没有仓位，已停止"
        if self.state == RUNNING:
            self.state = self.desired = DRAINING
            self.save_state()
            return f"开始有序退出：不再开仓，{len(self.lots)} 单按利润门槛一单一单平，平完自动停"
        return await self.start(DRAINING)

    def flatten(self) -> str:
        if self.state == HALTED:
            return "异常停机中：先处理并点「重新核对」"
        if not self.lots:
            return "手里没有仓位"
        if self.state == FLATTENING:
            return "已经在全部平仓了"
        self.state = FLATTENING
        self.desired = STOPPED
        self.save_state()
        job = asyncio.ensure_future(self._flatten_loop())
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)
        return f"开始全部平仓：{len(self.lots)} 单按现在的盘口一单一单平（不看利润）"

    async def _flatten_loop(self) -> None:
        waits = 0
        while self.lots and self.state == FLATTENING and not self._stop.is_set():
            if self.busy:
                await asyncio.sleep(0.05)
                continue
            self._merge_small_lots(self.lots[-1].hl_px)
            if self.lots[-1].extra.get("unclosable"):       # 剩下的不到最小下单额，交易所不收：别反复发
                self.state = STOPPED
                self._note("全部平仓没做完，已停止：剩下的一单不到交易所 10 美元的最小下单额，平不掉（两边还对冲着）。"
                           "到两家交易所手动平掉，再点「重新核对」。", "error")
                break
            sym = self.syms.get(self.lots[-1].symbol)
            plan = None
            if sym is not None:
                hl_book, lt_book = self._books(sym)
                if hl_book is not None and lt_book is not None and hl_book.top() and lt_book.top():
                    plan = self._close_plan(self.lots[-1], hl_book, lt_book, "flatten", 0.0, time.monotonic_ns(), None)
                    if plan is not None:
                        self.block_note = self._preflight(plan, hl_book, lt_book)
                        if self.block_note:
                            plan = None
            if plan is None:
                waits += 1
                if waits > 600:                 # 约 3 分钟都发不出去（Lighter 限频额度用完时要等额度回来，最多 1 分钟）
                    self.state = STOPPED
                    self._note(f"全部平仓没做完，已停止（{self.block_note or '盘口一直不可用 / 深度不够'}）。"
                               "剩下的仓位两边还对冲着。", "error")
                    break
                await asyncio.sleep(0.3 * max(self.settle_scale, 0.01))
                continue
            waits = 0
            await self._execute(plan)
            await asyncio.sleep(0.3 * self.settle_scale)
        if self.state == FLATTENING:
            self.state = STOPPED
            self._note("全部平仓完成，已停止" if not self.lots else "全部平仓中止，已停止")
        self.save_state()

    # ================================================================ 账户读数（只在后台慢慢读，不在下单路径上）
    @staticmethod
    def _norm_balance(venue: str, raw: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {"available": None, "shown": None, "equity": None, "note": raw.get("note", "")}
        if venue == HL:
            out["mode"] = raw.get("account_mode")
            if "usdc_available" in raw:
                out["available"] = out["shown"] = float(raw["usdc_available"])
                out["equity"] = float(raw.get("usdc_total") or 0)
            else:
                dexes = [v for k, v in raw.items() if k.startswith("dex_") and isinstance(v, dict)]
                if dexes:
                    out["equity"] = sum(float(d.get("account_value") or 0) for d in dexes)
                    out["shown"] = min(float(d.get("withdrawable") or 0) for d in dexes)
                    if raw.get("account_mode") == "disabled":      # 标准账户：每个 dex 的保证金分开，算得准才拦
                        out["available"] = out["shown"]
        else:
            if "available_balance" in raw:
                out["available"] = out["shown"] = float(raw["available_balance"])
            out["equity"] = float(raw.get("total_asset_value") or raw.get("collateral") or 0)
            out["taker_fee_tick"] = raw.get("taker_fee_tick")
        return out

    async def refresh_account(self) -> None:
        positions = await self._read_positions()           # 先读持仓；Lighter 的余额和持仓是同一个请求，接着读就不用再发
        hl_balance, lt_balance = await asyncio.gather(self.hl.balance(), self.lt.balance())
        if hl_balance.get("paper"):
            self.balances = {"at": beijing(time.time()), "paper": True}
        else:
            self.balances = {"at": beijing(time.time()), "entropy": self._norm_balance(HL, hl_balance),
                             "lighter": self._norm_balance(LT, lt_balance)}
        self._set_real(*positions)

    async def _check_consistency(self, fired_before: int) -> None:
        """实盘：交易所上的真实持仓和脚本记的对不上（被强平 / 自动减仓 / 手动动过）。

        刚成交的仓位在接口上会滞后一会儿，所以只在「读数前后 5 秒都没下过单」时才比；
        对不上就隔 2 秒再读一次，两次读数一样、还是对不上，才停机。
        """
        if not self.live or self.state not in (RUNNING, DRAINING) or not self.real:
            return
        sym = self.active
        if sym is None:
            return

        def quiet() -> bool:
            return (not self.busy and self.counters["fired"] == fired_before
                    and time.time() - self._last_trade_at >= 5 and self.state in (RUNNING, DRAINING))

        def differs() -> bool:
            return Decimal(self.real["hl"]) != self._lots_total(HL)[0] or \
                Decimal(self.real["lt"]) != self._lots_total(LT)[0]

        if not quiet() or not differs():
            return
        first = (self.real["hl"], self.real["lt"])
        await asyncio.sleep(2.0 * self.settle_scale)
        try:
            self._set_real(*await self._read_positions())
        except Exception:  # noqa: BLE001 —— 读不到就下次再说
            return
        if not quiet() or not differs() or (self.real["hl"], self.real["lt"]) != first:
            return
        await self._halt(f"交易所上的真实持仓和脚本记的对不上（脚本记的：Entropy {self._lots_total(HL)[0]}、"
                         f"Lighter {self._lots_total(LT)[0]}）。可能被强平 / 自动减仓，或者手动动过仓位", sym.pair, [])

    # ================================================================ 后台任务
    def _maybe_sample(self, sym: Sym, hl_book: LocalBook, lt_book: LocalBook, quote, normal_bp: Optional[float],
                      fees_bp: float, skew_ms: float, now: float) -> None:
        if now - sym.last_sample_at < 5.0:
            return
        sym.last_sample_at = now
        sizes = hl_book.top_sizes() or (None, None)

        def r(value: Optional[float], digits: int = 3) -> Any:
            return "" if value is None else round(value, digits)

        row: Dict[str, Any] = {
            "ts_ms": int(now * 1000), "symbol": sym.pair.symbol, "skew_ms": round(skew_ms, 2),
            "hl_bid": hl_book.best_bid(), "hl_ask": hl_book.best_ask(), "lt_bid": lt_book.best_bid(),
            "lt_ask": lt_book.best_ask(), "hl_bid_sz": sizes[0], "hl_ask_sz": sizes[1],
            "basis_bp": r(mid_basis_bp(hl_book, lt_book)), "fees_bp": r(fees_bp), "normal_bp": r(normal_bp),
            "hl_lag_ms": r(hl_book.lag_ms, 0), "lt_lag_ms": r(lt_book.lag_ms, 0),
        }
        if quote is not None:
            e_lt, e_hl = quote.entry_bp(LONG_LT), quote.entry_bp(LONG_HL)
            row.update({"qty": quote.qty, "entry_long_lt_bp": r(e_lt), "entry_long_hl_bp": r(e_hl),
                        "exit_cross_bp": r(quote.exit_cross_bp(LONG_LT))})
            if normal_bp is not None:
                row["net_normal_long_lt_bp"] = r(e_lt - quote.exit_cross_bp(LONG_LT) - fees_bp - normal_bp)
                row["net_normal_long_hl_bp"] = r(e_hl - quote.exit_cross_bp(LONG_HL) - fees_bp + normal_bp)
        try:
            self.store.sample(row, now)
        except OSError as error:
            log.warning("写样本失败：%s", error)

    def _feeds_fresh(self) -> bool:
        now_ns = time.monotonic_ns()
        return all(feed.stats.last_msg_ns and (now_ns - feed.stats.last_msg_ns) / 1e9 <= 6.0
                   for feed in (self.hl_feed, self.lt_feed))

    def sample_basis(self) -> None:
        """给每个币采一个中间价基差样本（行情不新鲜时不采）。"""
        if not self._feeds_fresh():
            return
        for sym in self.syms.values():
            sym.basis.resize(self.s.baseline_samples)
            hl_book, lt_book = self._books(sym)
            if hl_book is None or lt_book is None:
                continue
            basis = mid_basis_bp(hl_book, lt_book)
            if basis is not None:
                sym.basis.add(basis)

    async def _baseline_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(self.s.baseline_interval_ms / 1000.0)
            self.sample_basis()

    async def _housekeeping(self) -> None:
        last_account = 0.0
        last_log = time.monotonic()
        while not self._stop.is_set():
            await asyncio.sleep(1.0)
            self._roll_day(time.time())
            self.store.flush()
            mono = time.monotonic()
            every = 20.0 if self.state in (RUNNING, DRAINING, FLATTENING) else 30.0
            spare = self.lt.headroom()              # Lighter 限频紧：额度留给下单，不够就先不读账户
            if mono - last_account >= every and not self.busy and (not self.live or self.connected) \
                    and (spare is None or spare >= 25):
                last_account = mono
                fired = self.counters["fired"]
                try:
                    await self.refresh_account()
                except Exception as error:  # noqa: BLE001
                    self.balances = {"at": beijing(time.time()), "error": f"{type(error).__name__}: {error}"[:200]}
                else:
                    await self._check_consistency(fired)
            if mono - last_log >= 300:
                last_log = mono
                c = self.counters
                log.info("%s %s：%d 单；同步样本 %d，信号 %d（滞后假信号 %d，本地检查拦下 %d），发单 %d，平掉 %d 单，"
                         "累计净 %+.4f 美元；Entropy 推送延迟 P50 %.0fms", self.s.symbol or "未选币种",
                         STATE_TEXT[self.state], len(self.lots), c["sync"], c["signals"], c["phantom"], c["blocked"],
                         c["fired"], self.totals["cycles"], self.totals["net_usd"], self.lag.p50)

    async def run(self) -> None:
        self._tasks = [asyncio.create_task(self.hl_feed.run()), asyncio.create_task(self.lt_feed.run()),
                       asyncio.create_task(self._baseline_loop()), asyncio.create_task(self._housekeeping())]
        await self._stop.wait()

    async def shutdown(self) -> None:
        """进程退出：不再发新单，等在途的单子有结果，落盘。已有的对冲仓位不会自动平。"""
        resume = self.desired
        if self.state != HALTED:
            self.state = STOPPED
        self._stop.set()
        deadline = time.monotonic() + 20
        while self._jobs and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        self.hl_feed.stop()
        self.lt_feed.stop()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.state != HALTED:
            self.desired = resume          # 重启后回到原来的状态
        self.save_state()

    # ================================================================ 给面板的状态
    def calibration(self) -> Dict[str, Any]:
        values = sorted(self.calib)
        n = len(values)
        if n < 5:
            return {"n": n}

        def pick(q: float) -> float:
            return round(values[min(n - 1, max(0, int(round(q * (n - 1)))))], 2)

        hit = sum(1 for v in values if v >= self.s.profit_bp)
        return {"n": n, "p50": pick(0.5), "p75": pick(0.75), "p90": pick(0.9), "p95": pick(0.95), "p99": pick(0.99),
                "max": round(values[-1], 2), "hit": hit, "hit_pct": round(hit / n * 100, 2)}

    def overview(self) -> List[Dict[str, Any]]:
        minutes = max((time.time() - self.started_at) / 60.0, 0.05)
        rows = []
        for symbol, sym in self.syms.items():
            pair = sym.pair
            hl_book, lt_book = self._books(sym)
            spread_e = spread_l = None
            if hl_book is not None and hl_book.top():
                bid, ask = hl_book.top()
                spread_e = (ask - bid) / ((ask + bid) / 2) * 1e4
            if lt_book is not None and lt_book.top():
                bid, ask = lt_book.top()
                spread_l = (ask - bid) / ((ask + bid) / 2) * 1e4
            ref = self._ref_price(sym)
            rows.append({
                "symbol": symbol, "fee_rt_bp": round(pair.fee_round_trip_bp, 3),
                "spread_e_bp": None if spread_e is None else round(spread_e, 2),
                "spread_l_bp": None if spread_l is None else round(spread_l, 2),
                "cost_bp": None if spread_e is None or spread_l is None
                else round(spread_e + spread_l + pair.fee_round_trip_bp, 2),
                "basis": sym.basis.summary(), "sync_per_min": round(sym.n_sync / minutes, 1),
                "min_usd": round(pair.min_order_usd(ref), 1) if ref else None, "price": round(ref, 6) if ref else None,
                "max_leverage": min(pair.hl.max_leverage, pair.lt.max_leverage),
            })
        return rows

    def status(self) -> Dict[str, Any]:
        now = time.time()
        sym = self.active
        lots_view: List[Dict[str, Any]] = []
        position: Dict[str, Any] = {}
        market: Dict[str, Any] = {}
        baseline: Dict[str, Any] = {"count": 0, "need": self.s.baseline_samples}
        if sym is not None:
            pair = sym.pair
            market = dict(sym.last)
            baseline = {**sym.basis.summary(), "need": self.s.baseline_samples,
                        "ready": sym.basis.count >= self.s.baseline_samples}
            hl_book, lt_book = self._books(sym)
            fee_hl, fee_lt = float(pair.fee_hl), float(pair.fee_lt)
            total_net = 0.0
            marked = 0
            for lot in self.lots:
                mark = None
                if hl_book is not None and lt_book is not None and lot.max_qty > 0:
                    quote = make_quote(hl_book, lt_book, lot.max_qty)
                    if quote is not None:
                        mark = mark_position(lot, quote, fee_hl, fee_lt)
                        total_net += mark.net_usd
                        marked += 1
                lots_view.append({"id": lot.id, "opened": beijing(lot.opened_at), "held_sec": round(now - lot.opened_at),
                                  "qty_hl": str(lot.qty_hl), "qty_lt": str(lot.qty_lt), "hl_px": lot.hl_px,
                                  "lt_px": lot.lt_px, "fill_entry_bp": round(lot.fill_entry_bp, 2),
                                  "net_bp": None if mark is None else round(mark.net_bp, 2),
                                  "net_usd": None if mark is None else round(mark.net_usd, 4),
                                  "adopted": lot.adopted})
            if self.lots:
                notional = sum(l.notional for l in self.lots)
                position = {
                    "direction": self.lots[0].direction, "direction_text": DIRECTION_TEXT[self.lots[0].direction],
                    "qty_hl": str(sum((l.qty_hl for l in self.lots), Decimal(0))),
                    "qty_lt": str(sum((l.qty_lt for l in self.lots), Decimal(0))),
                    "notional": round(notional, 2),
                    "avg_entry_bp": round(sum(l.fill_entry_bp * l.notional for l in self.lots) / notional, 2)
                    if notional else None,
                    "net_usd_now": round(total_net, 4) if marked == len(self.lots) else None,
                }
        fire = sorted(self.fire_ms)
        cycles = self.totals["cycles"]
        return {
            "now": beijing(now), "mode": self.mode, "live": self.live, "connected": self.connected,
            "state": self.state, "state_text": STATE_TEXT[self.state], "halt_reason": self.halt_reason,
            "symbol": self.s.symbol, "busy": self.busy, "units": len(self.lots), "max_units": self.s.max_units,
            "blocked": self.opening_blocked(), "block_note": self.block_note,
            "baseline": baseline, "market": market, "position": position, "lots": lots_view,
            "counters": self.counters, "calibration": self.calibration(),
            "latency": {"fire_ms_p50": round(fire[len(fire) // 2], 2) if fire else None,
                        "fire_ms_max": round(fire[-1], 2) if fire else None,
                        "hl_lag_p50": round(self.lag.p50), "hl_lag_p90": round(self.lag.p90), "hl_lag_n": self.lag.count,
                        "last_order": self.last_order},
            "feeds": {"entropy": self.hl_feed.stats.view(), "lighter": self.lt_feed.stats.view()},
            "brokers": {"entropy": self.hl.health(), "lighter": self.lt.health()},
            "balances": self.balances, "real": self.real, "daily": self.daily,
            "totals": {**self.totals, "win_rate": round(self.totals["wins"] / cycles, 3) if cycles else None},
            "recent": list(self.recent)[:40], "alerts": list(self.alerts)[:40],
            "oi_capped": bool(sym and sym.pair.hl.coin in self.oi_capped), "overview": self.overview(),
        }
