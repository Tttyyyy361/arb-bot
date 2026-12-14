"""引擎的端到端测试：不连网。手动往两家的本地盘口里塞行情，下单走纸面券商或脚本化的假券商。

引擎看到的墙上时间是冻住的（FakeClock），两家行情的到达时刻也由测试给定，结果不取决于机器快慢。
"""
import asyncio
import csv
import json
import os
import tempfile
import time
import unittest
from decimal import Decimal
from unittest import mock

from helpers import make_pair

from hedgebot.book import LONG_HL, LONG_LT
from hedgebot.brokers import (FILLED, HL, LT, PARTIAL, REJECTED, UNFILLED, UNKNOWN, Broker, LegResult, PaperBroker,
                              VenuePosition)
from hedgebot.config import Settings
from hedgebot.engine import DRAINING, HALTED, RUNNING, STOPPED, Engine
from hedgebot.store import Store


class FakeClock:
    """顶替引擎模块里的 `time`：time() 返回冻住的时刻（测试自己拨），其余照旧。"""

    def __init__(self):
        self.now = time.time()

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class FakeBroker(Broker):
    """脚本化的券商：每次下单弹出脚本里的下一步；脚本用完就按限价全成交。自己记着仓位，读回时如实报。"""

    def __init__(self, venue, script=None):
        self.venue = venue
        self.live = True
        self.script = list(script or [])
        self.orders = []
        self.pos = {}
        self.reported = None          # 不是 None 时，positions() 报这个（模拟被强平 / 人工动过）
        self.prepared = []
        self.bal = {}

    async def prepare(self, pair, leverage):
        self.prepared.append((pair.symbol, leverage))

    async def balance(self):
        return dict(self.bal)

    async def place_ioc(self, pair, is_buy, qty, limit_px, reduce_only):
        self.orders.append({"buy": is_buy, "qty": qty, "limit": limit_px, "reduce_only": reduce_only})
        step = self.script.pop(0) if self.script else FILLED
        kind = step if isinstance(step, str) else step[0]
        result = LegResult(venue=self.venue, status=kind, is_buy=is_buy, req_qty=qty, limit_px=limit_px,
                           reduce_only=reduce_only, order_id=f"{self.venue}-{len(self.orders)}")
        if kind in (FILLED, PARTIAL):
            filled = qty if kind == FILLED else Decimal(str(step[1]))
            price = float(step[-1]) if not isinstance(step, str) and len(step) > (1 if kind == FILLED else 2) \
                else float(limit_px)
            result.filled_qty, result.avg_px, result.fee_usd = filled, price, 0.0
            self._apply(pair.symbol, filled if is_buy else -filled, price)
        elif kind == "unknown_but_filled":       # 应答不明，其实成交了
            result.status = UNKNOWN
            self._apply(pair.symbol, qty if is_buy else -qty, float(limit_px))
        else:
            result.detail = step[1] if not isinstance(step, str) and len(step) > 1 else "脚本：" + kind
        return result

    def _apply(self, symbol, delta, price):
        held = self.pos.get(symbol)
        qty = (held.qty if held else Decimal(0)) + delta
        if qty == 0:
            self.pos.pop(symbol, None)
        else:
            self.pos[symbol] = VenuePosition(qty=qty, entry_px=held.entry_px if held and (held.qty > 0) == (qty > 0)
                                             else price)

    async def positions(self):
        return dict(self.pos if self.reported is None else self.reported)


class EngineCase(unittest.IsolatedAsyncioTestCase):
    def build(self, *, live=False, hl=None, lt=None, **overrides):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = FakeClock()
        patcher = mock.patch("hedgebot.engine.time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.arrive_ns = time.monotonic_ns()      # 没特别指定时，两家行情算同一时刻到达
        self.settings = Settings()
        self.settings.apply(self.settings.validated({
            "symbol": "NVDA", "order_usd": 50, "max_units": 3, "profit_bp": 1.0, "cooldown_ms": 0,
            "baseline_samples": 50, **overrides}))
        self.pairs = {"NVDA": make_pair("NVDA", market_id=15), "AAPL": make_pair("AAPL", market_id=10)}
        self.store = Store(self.tmp.name)
        self.addCleanup(self.store.close)
        return self.make_engine(live, hl, lt)

    def make_engine(self, live=False, hl=None, lt=None):
        engine = Engine(self.pairs, self.store, self.settings)
        engine.settle_scale = 0.0
        self.engine = engine
        self.hl = hl or PaperBroker(HL, lambda p: engine.hl_feed.book(p.hl.coin), 0, lambda p: float(p.fee_hl))
        self.lt = lt or PaperBroker(LT, lambda p: engine.lt_feed.book(p.lt.market_id), 0, lambda p: float(p.fee_lt))
        engine.set_brokers(self.hl, self.lt, live=live)
        for _ in range(50):                        # 正常基差 = 0，样本已经采够
            engine.syms["NVDA"].basis.add(0.0)
        return engine

    async def started(self, **kwargs):
        engine = self.build(**kwargs)
        message = await engine.start()
        self.assertEqual(engine.state, RUNNING, message)
        return engine

    # ---- 塞行情 ----
    def push_lt(self, bid, ask, *, symbol="NVDA", age_ms=0.0, size=10.0, notify=True, recv_ns=None):
        pair = self.pairs[symbol]
        key = str(pair.lt.market_id)
        feed = self.engine.lt_feed
        b = feed.books[key]
        b.replace([(bid, size)], [(ask, size)])
        b.recv_ns = self.arrive_ns if recv_ns is None else recv_ns
        b.source_ms = int(self.clock.now * 1000 - age_ms)
        feed.ready[key] = True
        feed.stats.last_msg_ns = time.monotonic_ns()
        if notify:
            self.engine.on_update(LT, key)
        else:                                           # 只进回看记录，不触发评估
            self.engine._record_tape(self.engine.syms[symbol], b)

    def push_hl(self, bid, ask, *, symbol="NVDA", age_ms=230.0, size=10.0, recv_ns=None):
        pair = self.pairs[symbol]
        feed = self.engine.hl_feed
        b = feed.books[pair.hl.coin]
        b.set_top((bid, size), (ask, size))
        b.recv_ns = self.arrive_ns if recv_ns is None else recv_ns
        b.source_ms = int(self.clock.now * 1000 - age_ms)
        b.lag_ms = age_ms
        feed.ready[pair.hl.coin] = True
        feed.stats.last_msg_ns = time.monotonic_ns()
        self.engine.on_update(HL, pair.hl.coin)

    def stable_lt(self, bid, ask):
        """Lighter 这个价位已经稳了 1 秒（回看得到），现在还是它。"""
        self.push_lt(bid, ask, age_ms=1000, notify=False)
        self.push_lt(bid, ask, age_ms=5)

    def move_lt(self, bid, ask):
        """过了 2 秒，Lighter 换到新价位并稳住了。"""
        self.clock.now += 2
        self.stable_lt(bid, ask)

    def drift_baseline(self, normal_bp):
        """正常基差慢慢走到了 normal_bp（Entropy 长期比 Lighter 贵这么多）。"""
        basis = self.engine.syms["NVDA"].basis
        for _ in range(50):
            basis.add(normal_bp)

    async def settle(self):
        for _ in range(200):
            jobs = list(self.engine._jobs)
            if not jobs:
                break
            await asyncio.gather(*jobs, return_exceptions=True)
        await asyncio.sleep(0)

    async def signal(self, hl_bid=100.20, hl_ask=100.22):
        self.push_hl(hl_bid, hl_ask)
        await self.settle()

    def trades(self):
        path = os.path.join(self.tmp.name, "trades.csv")
        if not os.path.exists(path):
            return []
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))


class LadderTest(EngineCase):
    async def test_open_one_unit_then_close_it_when_the_spread_comes_back(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)               # Entropy 贵 20bp：卖 Entropy、买 Lighter
        self.assertEqual(len(engine.lots), 1)
        lot = engine.lots[0]
        self.assertEqual(lot.direction, LONG_LT)
        self.assertEqual((lot.qty_hl, lot.qty_lt), (Decimal("0.499"), Decimal("0.499")))   # 50 / 100.11 向下取到 0.001
        self.assertEqual((lot.hl_px, lot.lt_px), (100.20, 100.02))                         # 卖在买一、买在卖一
        self.assertAlmostEqual(lot.signal_entry_bp, 0.18 / 100.11 * 1e4, places=3)
        await self.signal(100.19, 100.21)               # 几乎没动：现在平是亏的，留着
        self.assertEqual(len(engine.lots), 2)           # 价差还在，又叠了一单
        engine.s.max_units = 1
        await self.signal(100.01, 100.03)               # 基差回来了：平掉一单
        await self.signal(100.01, 100.03)
        self.assertEqual(engine.lots, [])
        rows = self.trades()
        self.assertEqual(len(rows), 2)
        row = next(r for r in rows if r["hl_open_px"] == "100.2")
        qty = 0.499
        gross = (100.20 - 100.03) * qty + (100.00 - 100.02) * qty
        fee = 0.00009 * (100.20 + 100.03) * qty         # Entropy 开 + 平；Lighter 0
        self.assertAlmostEqual(float(row["gross_usd"]), gross, places=5)
        self.assertAlmostEqual(float(row["fee_usd"]), fee, places=5)
        self.assertAlmostEqual(float(row["net_usd"]), gross - fee, places=5)
        self.assertEqual((row["close_reason"], row["direction"]), ("take_profit", LONG_LT))
        self.assertEqual(engine.totals["cycles"], 2)
        self.assertEqual(engine.state, RUNNING)
        self.assertEqual(await self.hl.positions(), {})
        self.assertEqual(await self.lt.positions(), {})

    async def test_units_stack_to_the_cap_then_it_can_only_step_back(self):
        engine = await self.started(max_units=3)
        self.stable_lt(100.00, 100.02)
        for expected in (1, 2, 3, 3, 3):                # 到 3 单就不再开
            await self.signal(100.20, 100.22)
            self.assertEqual(len(engine.lots), expected)
        self.assertIn("到上限", engine.opening_blocked())
        self.assertEqual(engine.state, RUNNING)         # 不是停止：只是只平不开
        self.assertEqual((await self.hl.positions())["NVDA"].qty, Decimal("-1.497"))
        self.assertEqual((await self.lt.positions())["NVDA"].qty, Decimal("1.497"))
        await self.signal(100.01, 100.03)               # 3 → 2
        self.assertEqual(len(engine.lots), 2)
        await self.signal(100.20, 100.22)               # 2 → 3
        self.assertEqual(len(engine.lots), 3)
        for expected in (2, 1, 0, 0):
            await self.signal(100.01, 100.03)
            self.assertEqual(len(engine.lots), expected)
        self.assertEqual(len(self.trades()), 4)
        self.assertEqual(await self.hl.positions(), {})

    async def test_most_profitable_unit_is_closed_first(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        await self.signal(100.30, 100.32)               # 第二单开得更好
        self.assertEqual([l.hl_px for l in engine.lots], [100.20, 100.30])
        await self.signal(100.01, 100.03)
        self.assertEqual([l.hl_px for l in engine.lots], [100.20])
        self.assertEqual(self.trades()[0]["hl_open_px"], "100.3")

    async def test_other_direction_only_after_the_book_is_flat(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        self.assertEqual(engine.lots[0].direction, LONG_LT)
        self.move_lt(100.20, 100.22)                    # Lighter 涨上来了：手里这单现在平是赚的
        await self.settle()
        self.assertEqual(engine.lots, [])
        await self.signal(100.00, 100.02)               # 现在是 Lighter 贵：反方向开
        self.assertEqual(engine.lots[0].direction, LONG_HL)
        self.assertEqual((engine.lots[0].hl_px, engine.lots[0].lt_px), (100.02, 100.20))
        self.assertGreater((await self.hl.positions())["NVDA"].qty, 0)
        self.assertLess((await self.lt.positions())["NVDA"].qty, 0)

    async def test_reverse_signal_closes_a_unit_even_at_a_loss_then_flips(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        await self.signal(100.30, 100.32)               # 两单都是卖 Entropy、买 Lighter
        self.assertEqual([l.direction for l in engine.lots], [LONG_LT, LONG_LT])
        self.drift_baseline(50.0)                       # 基差走远了：Entropy 现在长期贵 50bp
        await self.signal(100.40, 100.42)               # 只贵 40bp = 相对偏便宜：反方向的信号
        self.assertEqual([l.hl_px for l in engine.lots], [100.20])      # 先平成交价差好的那一单
        row = self.trades()[0]
        self.assertEqual((row["close_reason"], row["hl_open_px"]), ("reverse_signal", "100.3"))
        self.assertLess(float(row["net_usd"]), 0)       # 这一单自己是亏的，照平
        self.assertLess(float(row["signal_close_net_bp"]), 1.0)
        await self.signal(100.40, 100.42)
        self.assertEqual(engine.lots, [])
        self.assertEqual(await self.hl.positions(), {})
        await self.signal(100.40, 100.42)               # 平到 0 了：同一个信号开反方向
        self.assertEqual([l.direction for l in engine.lots], [LONG_HL])
        self.assertEqual(engine.state, RUNNING)

    async def test_two_way_off_ignores_the_reverse_signal(self):
        engine = await self.started(two_way=False)
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        self.drift_baseline(50.0)
        await self.signal(100.40, 100.42)
        self.assertEqual([l.direction for l in engine.lots], [LONG_LT])
        self.assertEqual(self.trades(), [])

    async def test_reverse_signal_must_survive_the_lag_guard(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        self.drift_baseline(50.0)
        self.clock.now += 2
        self.push_lt(99.90, 99.92, age_ms=1000, notify=False)       # 0.23 秒前 Lighter 还在 99.90
        self.push_lt(100.00, 100.02, age_ms=5, notify=False)        # 刚涨上来：信号是 Entropy 没跟上造成的
        await self.signal(100.40, 100.42)
        self.assertEqual([l.direction for l in engine.lots], [LONG_LT])
        self.assertEqual(self.trades(), [])
        self.assertEqual(engine.counters["phantom"], 1)

    async def test_negative_baseline_direction_is_not_disabled(self):
        """正常基差 = +20bp（Entropy 长期贵 20bp）：现在两家一样 = Lighter 相对偏贵，照样开（开仓价差本身是负的）。"""
        engine = await self.started()
        basis = engine.syms["NVDA"].basis
        for _ in range(50):
            basis.add(20.0)
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)               # Entropy 贵 20bp = 正常水平：不开
        self.assertEqual(engine.lots, [])
        await self.signal(100.00, 100.02)               # 两家一样了：相对正常水平，Lighter 偏贵 20bp
        self.assertEqual(len(engine.lots), 1)
        lot = engine.lots[0]
        self.assertEqual(lot.direction, LONG_HL)        # 多 Entropy、空 Lighter
        self.assertLess(lot.signal_entry_bp, 0)         # 开仓可成交价差本身是负的，照样开
        self.assertGreater(lot.net_normal_bp, 10)
        await self.signal(100.20, 100.22)               # 回到正常水平：平掉，赚到
        self.assertEqual(engine.lots, [])
        self.assertGreater(float(self.trades()[0]["net_usd"]), 0)

    async def test_no_open_until_enough_baseline_samples(self):
        engine = await self.started(baseline_samples=60)          # 手里只有 50 个
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        self.assertEqual(engine.lots, [])
        self.assertIn("采集基准样本 50/60", engine.opening_blocked())
        self.push_hl(100.00, 100.02)
        for _ in range(10):
            engine.sample_basis()
        self.assertEqual(engine.syms["NVDA"].basis.count, 60)
        await self.signal(100.20, 100.22)
        self.assertEqual(len(engine.lots), 1)

    async def test_stopped_and_too_small_orders_do_nothing(self):
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        await self.signal()                             # 没点启动
        self.assertEqual(engine.lots, [])
        self.pairs["NVDA"].lt.min_base = Decimal("5")   # 这个币最小要 5 个
        self.assertIn("单笔金额太小", await engine.start())
        self.assertEqual(engine.state, STOPPED)
        self.assertEqual(engine.set_symbol("TSLA"), "两家没有这个同名合约")
        self.assertEqual(engine.set_symbol("AAPL"), "")
        self.assertEqual(engine.s.symbol, "AAPL")


class SyncTest(EngineCase):
    async def test_only_synchronised_arrivals_are_evaluated(self):
        engine = await self.started()
        base = time.monotonic_ns()
        self.push_lt(100.00, 100.02, age_ms=1000, notify=False)
        self.push_lt(100.00, 100.02, age_ms=5, recv_ns=base)
        self.push_hl(100.20, 100.22, recv_ns=base + 6_000_000)       # 晚到 6ms：不算同步
        await self.settle()
        self.assertEqual(engine.counters["sync"], 0)
        self.assertEqual(engine.lots, [])
        self.push_hl(100.20, 100.22, recv_ns=base + 4_000_000)       # 4ms：算
        await self.settle()
        self.assertEqual(engine.counters["sync"], 1)
        self.assertEqual(len(engine.lots), 1)

    async def test_lagging_entropy_quote_is_a_phantom_signal(self):
        """Lighter 刚跌、Entropy 的行情还是 230ms 前的：看着有 20bp 价差，其实 230ms 前两家是平的。"""
        engine = await self.started()
        self.push_lt(100.20, 100.22, age_ms=1000, notify=False)
        self.push_lt(100.00, 100.02, age_ms=5)                        # 5ms 前 Lighter 掉下来了
        await self.signal(100.20, 100.22)                             # Entropy 这条是 230ms 前的盘口
        c = engine.counters
        self.assertEqual((c["sync"], c["signals"], c["phantom"], c["fired"]), (1, 1, 1, 0))
        self.assertEqual(engine.lots, [])

    async def test_lag_guard_off_trades_on_the_synced_books_only(self):
        engine = await self.started(lag_guard=False)
        self.push_lt(100.20, 100.22, age_ms=1000, notify=False)
        self.push_lt(100.00, 100.02, age_ms=5)
        await self.signal(100.20, 100.22)
        self.assertEqual(len(engine.lots), 1)

    async def test_no_lookback_means_no_trade(self):
        engine = await self.started()
        self.push_lt(100.00, 100.02, age_ms=5)                        # Lighter 只有刚到的这一条，够不到 230ms 前
        await self.signal(100.20, 100.22)
        self.assertEqual((engine.counters["signals"], engine.counters["noalign"], engine.counters["fired"]), (1, 1, 0))

    async def test_phantom_profit_does_not_close(self):
        engine = await self.started(max_units=1)
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        self.assertEqual(len(engine.lots), 1)
        self.push_lt(100.20, 100.22, age_ms=5)          # Lighter 突然涨上来（5ms 前），Entropy 行情还停在 230ms 前
        await self.settle()
        self.assertEqual(len(engine.lots), 1)
        self.assertEqual(self.trades(), [])


class PreflightTest(EngineCase):
    async def test_thin_entropy_top_of_book_is_not_fired_at(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22, size=0.6)          # 顶档 0.6 < 0.499 × 2
        await self.settle()
        self.assertEqual(engine.lots, [])
        self.assertEqual(engine.counters["blocked"], 1)
        self.assertIn("Entropy 盘口", engine.block_note)
        await self.signal(100.20, 100.22)
        self.assertEqual(len(engine.lots), 1)

    async def test_stale_feed_is_not_fired_at(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        engine.lt_feed.stats.last_msg_ns = time.monotonic_ns() - 10_000_000_000
        feed = engine.hl_feed
        book = feed.books["io:NVDA"]
        book.set_top((100.20, 10.0), (100.22, 10.0))
        book.recv_ns, book.source_ms, book.lag_ms = self.arrive_ns, int(self.clock.now * 1000 - 230), 230.0
        feed.ready["io:NVDA"] = True
        feed.stats.last_msg_ns = time.monotonic_ns()
        engine.on_update(HL, "io:NVDA")
        await self.settle()
        self.assertEqual(engine.lots, [])
        self.assertIn("Lighter 行情超过", engine.block_note)

    async def test_exchange_side_blocks_stop_orders_before_they_are_sent(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        engine.lt_no_open = {"NVDA": "Lighter 这个合约现在只允许减仓，交易所不收新开仓单"}
        await self.signal(100.20, 100.22)
        self.assertEqual((engine.lots, engine.counters["fired"]), ([], 0))
        self.assertIn("只允许减仓", engine.opening_blocked())
        engine.lt_no_open = {}
        await self.signal(100.20, 100.22)
        self.assertEqual(len(engine.lots), 1)
        engine.lt_no_trade = {"NVDA": "Lighter 这个合约现在停了（不是 active 或被冻结）"}
        await self.signal(100.01, 100.03)               # 该平了，但 Lighter 那边停了：两张单都不发
        self.assertEqual((len(engine.lots), engine.counters["fired"]), (1, 1))
        self.assertIn("停了", engine.block_note)
        engine.oi_capped = {"io:NVDA"}
        engine.lt_no_trade = {}
        self.assertIn("Entropy 这个合约的总持仓量到上限", engine.opening_blocked())
        await self.signal(100.01, 100.03)               # 持仓量到上限只挡开仓，平仓照常
        self.assertEqual(engine.lots, [])

    async def test_margin_shortfall_blocks_opening_in_live(self):
        hl, lt = FakeBroker(HL), FakeBroker(LT)
        hl.bal = {"account_mode": "disabled", "dex_io": {"account_value": 5.0, "withdrawable": 5.0, "margin_used": 0}}
        lt.bal = {"available_balance": 1000.0, "total_asset_value": 1000.0}
        engine = await self.started(live=True, hl=hl, lt=lt)
        self.stable_lt(100.00, 100.02)
        await self.signal()
        self.assertEqual(hl.orders, [])
        self.assertIn("Entropy 可用保证金", engine.opening_blocked())
        hl.bal["dex_io"]["withdrawable"] = 40.0         # 够开两单（每单约 16.7 × 1.2）
        await engine.refresh_account()
        await self.signal()
        self.assertEqual(len(engine.lots), 1)
        self.assertEqual(hl.prepared, [("NVDA", 3)])
        self.assertAlmostEqual(engine.balances["entropy"]["available"], 40.0 - engine.lots[0].notional / 3, places=6)
        await self.signal()                             # 余额还没重读，但这一单占的保证金已经在本地扣掉了
        self.assertEqual(len(engine.lots), 2)
        await self.signal()                             # 剩 6.7：不够第三单，不发
        self.assertEqual((len(engine.lots), len(hl.orders)), (2, 2))
        self.assertIn("Entropy 可用保证金", engine.opening_blocked())


class HaltTest(EngineCase):
    async def open_with(self, hl_script, lt_script, **overrides):
        self.build(live=True, hl=FakeBroker(HL, hl_script), lt=FakeBroker(LT, lt_script), **overrides)
        message = await self.engine.start()
        self.assertEqual(self.engine.state, RUNNING, message)
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        return self.engine

    async def test_entropy_limit_is_the_signal_price_and_lighter_keeps_the_wide_limit(self):
        engine = await self.open_with([], [])
        self.assertTrue(engine.s.tight)                 # 默认就是紧限价
        self.assertEqual(len(engine.lots), 1)
        hl_order, lt_order = self.hl.orders[0], self.lt.orders[0]
        self.assertEqual((hl_order["buy"], lt_order["buy"]), (False, True))
        self.assertEqual(hl_order["qty"], lt_order["qty"])
        self.assertFalse(hl_order["reduce_only"] or lt_order["reduce_only"])
        self.assertEqual(float(hl_order["limit"]), 100.20)      # Entropy：就是信号那一刻看到的买一价，一分不让
        # Lighter：盘口吃到的那一档 ± 20bp（允许打穿到哪，不是成交价）
        self.assertAlmostEqual(float(lt_order["limit"]), 100.02 * (1 + 0.002), places=6)

    async def test_entropy_tolerance_and_tight_off(self):
        await self.open_with([], [], hl_tol_bp=1.0)
        self.assertAlmostEqual(float(self.hl.orders[0]["limit"]), 100.20 * (1 - 0.0001), places=6)
        await self.open_with([], [], tight=False)
        self.assertAlmostEqual(float(self.hl.orders[0]["limit"]), 100.20 * (1 - 0.002), places=6)

    async def test_entropy_miss_voids_the_order_and_lighter_is_never_sent(self):
        engine = await self.open_with([UNFILLED, UNFILLED, UNFILLED, UNFILLED, (FILLED, 100.20)], [(FILLED, 100.02)])
        for _ in range(3):                              # 连着作废不算异常：不停机、不歇 15 秒
            await self.signal(100.20, 100.22)
        self.assertEqual((engine.state, engine.lots, engine.totals["misses"]), (RUNNING, [], 4))
        self.assertEqual(self.lt.orders, [])
        self.assertEqual(await self.hl.positions(), {})
        await self.signal(100.20, 100.22)               # 这次价还在：成交，Lighter 才发
        self.assertEqual((len(engine.lots), len(self.lt.orders)), (1, 1))

    async def test_tight_limit_never_fires_both_legs_at_once(self):
        engine = await self.open_with([UNFILLED], [(FILLED, 100.02)], exec_mode="both")
        self.assertEqual((engine.state, engine.lots, self.lt.orders), (RUNNING, [], []))

    async def test_close_miss_keeps_the_unit_hedged_and_retries(self):
        engine = await self.open_with([(FILLED, 100.20), UNFILLED, (FILLED, 100.03)],
                                      [(FILLED, 100.03), (FILLED, 100.00)], max_units=1)
        self.assertEqual(len(engine.lots), 1)
        await self.signal(100.01, 100.03)               # 该平了，但 Entropy 按看到的价没成交
        lot = engine.lots[0]
        self.assertEqual((engine.state, lot.qty_hl, lot.qty_lt), (RUNNING, Decimal("0.499"), Decimal("0.499")))
        self.assertEqual(len(self.lt.orders), 1)        # Lighter 的平仓单没有发
        self.assertEqual(len(lot.extra["legs"]), 2)     # 没成交的腿不进这一单的记录
        close_order = self.hl.orders[1]
        self.assertTrue(close_order["reduce_only"] and close_order["buy"])
        self.assertEqual(float(close_order["limit"]), 100.03)
        await self.signal(100.01, 100.03)               # 再试：成交
        self.assertEqual(engine.lots, [])
        row = self.trades()[0]
        self.assertEqual(float(row["open_hl_slip_bp"]), 0.0)
        self.assertAlmostEqual(float(row["open_lt_slip_bp"]), 0.01 / 100.02 * 1e4, places=2)   # Lighter 买贵了 1 分
        self.assertEqual((float(row["close_hl_slip_bp"]), float(row["close_lt_slip_bp"])), (0.0, 0.0))

    MIN_VALUE = (REJECTED, "Order must have minimum value of $10. asset=200014")

    async def test_leftover_under_the_exchange_minimum_is_merged_into_another_unit(self):
        engine = await self.open_with([(FILLED, 100.20), (FILLED, 100.20), (PARTIAL, "0.4", 100.03)],
                                      [(FILLED, 100.02), (FILLED, 100.02), (FILLED, 100.00), (FILLED, 100.00)])
        await self.signal(100.20, 100.22)
        self.assertEqual([l.qty_hl for l in engine.lots], [Decimal("0.499"), Decimal("0.499")])
        await self.signal(100.01, 100.03)               # 平第一单，Entropy 只成交 0.4：剩 0.099 ≈ 9.9 美元
        self.assertEqual([l.qty_hl for l in engine.lots], [Decimal("0.099"), Decimal("0.499")])
        self.assertEqual(self.lt.orders[-1]["qty"], Decimal("0.4"))
        await self.signal(100.01, 100.03)               # 零头并进另一单，一起平掉（0.598 ≈ 60 美元，交易所收）
        self.assertEqual(self.hl.orders[-1]["qty"], Decimal("0.598"))
        self.assertEqual((engine.lots, engine.state), ([], RUNNING))
        self.assertEqual((await self.hl.positions(), await self.lt.positions()), ({}, {}))
        rows = self.trades()
        self.assertEqual(len(rows), 1)                  # 两单并成一单记账，现金流归零、盈亏可信
        self.assertEqual((rows[0]["qty_hl"], rows[0]["note"]), ("0.998", ""))

    async def test_a_lone_unit_too_small_to_close_is_parked_not_an_incident(self):
        engine = await self.open_with([(PARTIAL, "0.05", 100.20), self.MIN_VALUE, (FILLED, 100.20)],
                                      [(FILLED, 100.02)] * 3 + [(FILLED, 100.00)] * 4)
        self.assertEqual([l.qty_hl for l in engine.lots], [Decimal("0.05")])       # 开仓只成交了 5 美元
        await self.signal(100.01, 100.03)               # 该平了，交易所不收这么小的单
        self.assertEqual((engine.state, engine.rejects, len(engine.lots)), (RUNNING, 0, 1))
        self.assertIn("最小下单额", engine.alerts[0]["text"])
        self.clock.now += 6
        for _ in range(5):                              # 不再去碰它：不会一直被拒、不会停机
            await self.signal(100.01, 100.03)
        self.assertEqual((len(self.hl.orders), engine.state), (2, RUNNING))
        await self.signal(100.20, 100.22)               # 同方向又开了一单
        await self.signal(100.20, 100.22)
        self.assertEqual(sum(l.qty_hl for l in engine.lots) % Decimal("0.499"), Decimal("0.05"))
        self.assertFalse(any(l.extra.get("unclosable") for l in engine.lots if l.qty_hl > Decimal("0.05")))
        engine.s.max_units = 1
        for _ in range(4):
            await self.signal(100.01, 100.03)           # 并进去之后能平了
        self.assertEqual((engine.lots, engine.state), ([], RUNNING))

    async def test_flatten_stops_instead_of_hammering_an_unclosable_leftover(self):
        engine = await self.open_with([(PARTIAL, "0.05", 100.20), self.MIN_VALUE], [])
        engine.flatten()
        await self.settle()
        self.assertEqual((engine.state, len(engine.lots), len(self.hl.orders)), (STOPPED, 1, 2))
        self.assertIn("手动平掉", engine.alerts[0]["text"])

    async def test_flatten_ignores_the_tight_limit(self):
        engine = await self.open_with([(FILLED, 100.20)], [(FILLED, 100.02)])
        engine.flatten()
        await self.settle()
        self.assertEqual(engine.lots, [])
        self.assertAlmostEqual(float(self.hl.orders[1]["limit"]), 100.22 * (1 + 0.002), places=6)

    async def test_single_leg_stops_the_whole_bot(self):
        engine = await self.open_with([(FILLED, 100.20)], [UNFILLED])
        self.assertEqual(engine.state, HALTED)
        self.assertEqual(engine.lots, [])
        self.assertEqual((len(self.hl.orders), len(self.lt.orders)), (1, 1))     # 不补单、不反向
        text = engine.alerts[0]["text"]
        for piece in ("开仓单腿", "Entropy 空 0.499", "Lighter 空仓", "重新核对"):
            self.assertIn(piece, text)
        for _ in range(3):                              # 信号还在，但脚本已经停了
            await self.signal(100.20, 100.22)
        await self.signal(100.01, 100.03)
        self.assertEqual((len(self.hl.orders), len(self.lt.orders)), (1, 1))
        self.assertIn("重新核对", await engine.start())
        self.assertEqual(engine.state, HALTED)
        self.assertIn("异常停机", engine.flatten())
        self.assertEqual(engine.totals["halts"], 1)

    async def test_recheck_after_flattening_by_hand(self):
        engine = await self.open_with([(FILLED, 100.20)], [UNFILLED])
        self.assertIn("还没对上", await engine.recheck())             # 还没处理
        self.assertEqual(engine.state, HALTED)
        self.hl.pos.clear()                                           # 人到交易所把 Entropy 那条腿平了
        message = await engine.recheck()
        self.assertIn("核对通过：两边都是空仓", message)
        self.assertEqual((engine.state, engine.halt_reason), (STOPPED, ""))
        self.assertEqual(await engine.start(), "已启动")
        await self.signal(100.20, 100.22)
        self.assertEqual(len(engine.lots), 1)

    async def test_recheck_after_hedging_by_hand_adopts_the_real_position(self):
        engine = await self.open_with([(FILLED, 100.20)], [UNFILLED])
        self.lt.pos["NVDA"] = VenuePosition(Decimal("0.499"), 100.05)       # 人在 Lighter 上补了那条腿
        message = await engine.recheck()
        self.assertIn("核对通过", message)
        self.assertIn("按 1 单记账", message)
        lot = engine.lots[0]
        self.assertTrue(lot.adopted)
        self.assertEqual((lot.direction, lot.qty_hl, lot.qty_lt, lot.hl_px, lot.lt_px),
                         (LONG_LT, Decimal("0.499"), Decimal("0.499"), 100.20, 100.05))
        self.assertEqual(engine.state, STOPPED)
        # 人把两边都加到 1.0：按真实持仓切成 2 单
        self.hl.pos["NVDA"] = VenuePosition(Decimal("-1"), 100.2)
        self.lt.pos["NVDA"] = VenuePosition(Decimal("1"), 100.0)
        self.assertIn("按 2 单记账", await engine.recheck())
        self.assertEqual(sum(l.qty_hl for l in engine.lots), Decimal("1"))
        self.assertEqual(sum(l.qty_lt for l in engine.lots), Decimal("1"))
        await engine.start()
        await self.signal(100.01, 100.03)                             # 接管的仓位照常按利润平
        self.assertEqual(len(engine.lots), 1)
        self.assertTrue(self.hl.orders[-1]["reduce_only"] and self.hl.orders[-1]["buy"])

    async def test_same_direction_or_unequal_positions_never_pass_recheck(self):
        engine = await self.open_with([(FILLED, 100.20)], [UNFILLED])
        self.lt.pos["NVDA"] = VenuePosition(Decimal("-0.499"), 100.05)      # 两边同向
        self.assertIn("还没对上", await engine.recheck())
        self.lt.pos["NVDA"] = VenuePosition(Decimal("0.2"), 100.05)         # 方向对、数量差太多
        self.assertIn("还没对上", await engine.recheck())
        self.assertEqual(engine.state, HALTED)

    async def test_unknown_result_stops_and_never_resends(self):
        engine = await self.open_with([(FILLED, 100.20)], ["unknown_but_filled"])
        self.assertEqual(engine.state, HALTED)
        self.assertIn("结果不明", engine.halt_reason)
        self.assertEqual(len(self.lt.orders), 1)
        self.assertIn("核对通过", await engine.recheck())             # 其实成交了：两边对冲，接管
        self.assertEqual(len(engine.lots), 1)

    async def test_clean_miss_is_not_an_incident_but_repeated_rejections_are(self):
        engine = await self.open_with([UNFILLED, REJECTED, REJECTED, REJECTED], [UNFILLED, REJECTED, REJECTED, REJECTED])
        self.assertEqual((engine.state, engine.totals["misses"], engine.lots), (RUNNING, 1, []))
        for expected in (RUNNING, RUNNING, HALTED):
            self.clock.now += 20                                      # 被拒之后歇 15 秒
            await self.signal(100.20, 100.22)
            self.assertEqual(engine.state, expected)
        self.assertIn("连续 3 次下单被交易所拒绝", engine.halt_reason)

    async def test_close_single_leg_stops_too(self):
        engine = await self.open_with([(FILLED, 100.20)], [(FILLED, 100.02), UNFILLED])
        self.assertEqual(len(engine.lots), 1)
        await self.signal(100.01, 100.03)
        self.assertEqual(engine.state, HALTED)
        self.assertIn("平仓单腿", engine.halt_reason)
        self.assertEqual((engine.lots[0].qty_hl, engine.lots[0].qty_lt), (Decimal("0"), Decimal("0.499")))
        self.assertIn("Lighter 多 0.499", engine.alerts[0]["text"])
        self.assertEqual(self.trades(), [])
        hl_close, lt_close = self.hl.orders[1], self.lt.orders[1]
        self.assertTrue(hl_close["reduce_only"] and lt_close["reduce_only"])
        self.assertEqual((hl_close["buy"], lt_close["buy"]), (True, False))

    async def test_firing_both_legs_at_once_turns_an_entropy_partial_into_a_single_leg(self):
        engine = await self.open_with([(PARTIAL, "0.2", 100.20)], [(FILLED, 100.02)], exec_mode="both", tight=False)
        self.assertEqual(engine.state, HALTED)          # 差 0.299 ≈ 30 美元
        self.assertIn("Entropy 成交 0.2，Lighter 成交 0.499", engine.halt_reason)

    async def test_by_default_lighter_is_sized_to_what_entropy_really_filled(self):
        engine = await self.open_with([(PARTIAL, "0.3", 100.20), UNFILLED, REJECTED], [(FILLED, 100.02)])
        self.assertEqual(engine.s.exec_mode, "hl_first")
        self.assertEqual(self.lt.orders[0]["qty"], Decimal("0.3"))                 # Entropy 只成交 0.3：Lighter 也只发 0.3
        self.assertEqual((engine.lots[0].qty_hl, engine.lots[0].qty_lt), (Decimal("0.3"), Decimal("0.3")))
        self.assertEqual(engine.state, RUNNING)
        await self.signal(100.20, 100.22)               # Entropy 没成交：Lighter 那张单根本不发，什么都没发生
        self.assertEqual(len(self.lt.orders), 1)
        self.clock.now += 2
        await self.signal(100.20, 100.22)               # Entropy 被拒：Lighter 也不发，没有仓位留下
        self.assertEqual((len(self.hl.orders), len(self.lt.orders)), (3, 1))
        self.assertEqual((engine.state, len(engine.lots), engine.totals["misses"]), (RUNNING, 1, 2))

    async def test_closing_is_sized_to_the_entropy_fill_too(self):
        engine = await self.open_with([(FILLED, 100.20), (PARTIAL, "0.2", 100.03), (FILLED, 100.03)],
                                      [(FILLED, 100.02), (FILLED, 100.00), (FILLED, 100.00)])
        self.assertEqual(len(engine.lots), 1)
        await self.signal(100.01, 100.03)               # 平仓时 Entropy 只平掉 0.2：Lighter 也只平 0.2，剩下的还对冲着
        self.assertEqual(self.lt.orders[1]["qty"], Decimal("0.2"))
        self.assertTrue(self.lt.orders[1]["reduce_only"])
        self.assertEqual((engine.state, len(engine.lots)), (RUNNING, 1))
        self.assertEqual((engine.lots[0].qty_hl, engine.lots[0].qty_lt), (Decimal("0.299"), Decimal("0.299")))
        self.assertEqual(self.trades(), [])
        await self.signal(100.01, 100.03)               # 下一次把剩下的平完，记一行
        self.assertEqual(engine.lots, [])
        row = self.trades()[0]
        self.assertEqual((row["qty_hl"], row["qty_lt"]), ("0.499", "0.499"))
        self.assertAlmostEqual(float(row["gross_usd"]), (100.20 - 100.03) * 0.499 + (100.00 - 100.02) * 0.499, places=5)

    async def test_exchange_position_drift_is_noticed(self):
        engine = await self.open_with([], [])
        self.assertEqual(len(engine.lots), 1)
        fired = engine.counters["fired"]
        self.hl.reported = {}                           # Entropy 那条腿没了（被强平 / 人手动平了）
        await engine.refresh_account()
        await engine._check_consistency(fired)          # 刚成交完 5 秒内：读数可能滞后，不比
        self.assertEqual(engine.state, RUNNING)
        self.clock.now += 10
        await engine._check_consistency(fired)          # 隔 2 秒再读一次还是这样：停
        self.assertEqual(engine.state, HALTED)
        self.assertIn("对不上", engine.halt_reason)
        self.assertIn("Entropy 空仓", engine.halt_reason)

    async def test_a_stale_position_reading_does_not_stop_the_bot(self):
        engine = await self.open_with([], [])
        fired = engine.counters["fired"]
        self.clock.now += 10
        real = dict(self.hl.pos)
        self.hl.reported = {}                           # 第一次读到的是旧数（还没反映刚才的成交）
        await engine.refresh_account()

        async def fresh():
            return real
        self.hl.positions = fresh                       # 再读一次就对了
        await engine._check_consistency(fired)
        self.assertEqual(engine.state, RUNNING)


class ButtonsTest(EngineCase):
    async def two_units(self):
        engine = await self.started()
        self.stable_lt(100.00, 100.02)
        await self.signal(100.20, 100.22)
        await self.signal(100.20, 100.22)
        self.assertEqual(len(engine.lots), 2)
        return engine

    async def test_orderly_exit_only_closes_and_stops_when_flat(self):
        engine = await self.two_units()
        self.assertIn("有序退出", await engine.drain())
        self.assertEqual(engine.state, DRAINING)
        await self.signal(100.20, 100.22)               # 价差还在，但不再开
        self.assertEqual(len(engine.lots), 2)
        await self.signal(100.01, 100.03)
        self.assertEqual((len(engine.lots), engine.state), (1, DRAINING))
        await self.signal(100.01, 100.03)
        self.assertEqual((engine.lots, engine.state, engine.desired), ([], STOPPED, STOPPED))
        self.assertIn("没有仓位", await engine.drain())

    async def test_orderly_exit_also_steps_back_on_reverse_signals(self):
        engine = await self.two_units()
        await engine.drain()
        self.drift_baseline(50.0)                       # 价差走远了，这两单自己够不到门槛
        await self.signal(100.40, 100.42)
        self.assertEqual((len(engine.lots), engine.state), (1, DRAINING))
        await self.signal(100.40, 100.42)
        self.assertEqual((engine.lots, engine.state), ([], STOPPED))
        await self.signal(100.40, 100.42)               # 退出完了，不会再开反方向
        self.assertEqual(engine.lots, [])
        self.assertEqual({r["close_reason"] for r in self.trades()}, {"reverse_signal"})

    async def test_flatten_closes_everything_at_market(self):
        engine = await self.two_units()
        self.assertIn("全部平仓", engine.flatten())
        await self.settle()
        self.assertEqual((engine.lots, engine.state), ([], STOPPED))
        rows = self.trades()
        self.assertEqual([r["close_reason"] for r in rows], ["flatten", "flatten"])
        self.assertTrue(all(float(r["net_usd"]) < 0 for r in rows))      # 价差没回来就平：亏点差和手续费，照实记
        self.assertEqual(await self.hl.positions(), {})

    async def test_recheck_is_only_for_a_stopped_bot(self):
        engine = await self.two_units()
        self.assertIn("先点「停止」", await engine.recheck())
        self.assertEqual((engine.state, len(engine.lots)), (RUNNING, 2))
        engine.stop_trading()
        self.assertIn("按 2 单记账", await engine.recheck())

    async def test_stop_keeps_the_hedged_units_and_does_nothing(self):
        engine = await self.two_units()
        self.assertIn("2 单留着", engine.stop_trading())
        await self.signal(100.01, 100.03)
        await self.signal(100.20, 100.22)
        self.assertEqual((len(engine.lots), engine.state), (2, STOPPED))
        self.assertIn("不能换币种", engine.set_symbol("AAPL"))

    async def test_units_survive_a_restart(self):
        engine = await self.two_units()
        saved = [lot.to_json() for lot in engine.lots]
        again = self.make_engine()
        self.assertEqual([lot.to_json() for lot in again.lots], saved)
        self.assertEqual((again.state, again.desired), (STOPPED, RUNNING))       # 重启后先停着，desired 记着原来在跑
        self.assertEqual((await self.hl.positions())["NVDA"].qty, Decimal("-0.998"))
        self.assertEqual((await self.lt.positions())["NVDA"].qty, Decimal("0.998"))
        self.assertEqual(again.totals["opens"], 2)
        live = self.make_engine(live=True, hl=FakeBroker(HL), lt=FakeBroker(LT))
        self.assertEqual(live.lots, [])                 # 纸面的单子不会带到实盘

    async def test_status_is_json_serialisable(self):
        engine = await self.two_units()
        status = json.loads(json.dumps(engine.status(), default=str))
        self.assertEqual((status["units"], status["state"], status["mode"]), (2, RUNNING, "paper"))
        self.assertEqual(status["position"]["qty_hl"], "0.998")
        self.assertEqual(len(status["lots"]), 2)
        self.assertEqual({row["symbol"] for row in status["overview"]}, {"NVDA", "AAPL"})
        self.assertEqual(status["calibration"]["n"], 2)


if __name__ == "__main__":
    unittest.main()
