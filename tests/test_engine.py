"""引擎的端到端测试：不连网。手动往两家的本地盘口里塞行情，下单走纸面券商或脚本化的假券商。

引擎看到的墙上时间是冻住的（FakeClock），两家行情的到达时刻也由测试给定，结果不取决于机器快慢。
"""
import asyncio
import csv
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest import mock

from helpers import make_pair

from hedgebot.book import LONG_HL, LONG_LT
from hedgebot.brokers import (FILLED, HL, LT, PARTIAL, REJECTED, UNFILLED, UNKNOWN, Broker, LegResult, PaperBroker,
                              VenuePosition)
from hedgebot.config import from_dict
from hedgebot.engine import Engine, us_session
from hedgebot.store import Store

KEY = "11" * 32


class FakeBroker(Broker):
    """脚本化的券商：每次下单弹出脚本里的下一步；脚本用完就按限价全成交。自己记着仓位，读回时如实报。"""

    def __init__(self, venue, script=None, live=True):
        self.venue = venue
        self.live = live
        self.script = list(script or [])
        self.orders = []
        self.pos = {}
        self.reported = None          # 不是 None 时，positions() 报这个（模拟读数滞后 / 人工处理过）
        self.prepared = []
        self.fail_prepare = False

    async def prepare(self, pair, leverage):
        if self.fail_prepare:
            from hedgebot.brokers import BrokerError
            raise BrokerError("设杠杆被拒")
        self.prepared.append((pair.symbol, leverage))

    async def place_ioc(self, pair, is_buy, qty, limit_px, reduce_only):
        self.orders.append({"buy": is_buy, "qty": qty, "limit": limit_px, "reduce_only": reduce_only})
        step = self.script.pop(0) if self.script else "filled"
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
            result.detail = "脚本：" + kind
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


class FakeClock:
    """顶替引擎模块里的 `time`：time() 返回冻住的时刻（测试自己拨），其余照旧。"""

    def __init__(self):
        self.now = time.time()

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class EngineCase(unittest.IsolatedAsyncioTestCase):
    def build(self, *, live=False, hl=None, lt=None, **overrides):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = FakeClock()
        patcher = mock.patch("hedgebot.engine.time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.arrive_ns = time.monotonic_ns()      # 没特别指定时，两家行情算同一时刻到达
        raw = {
            "mode": "live" if live else "paper", "data_dir": self.tmp.name, "record_samples": False,
            "strategy": {"order_usd": 50, "cooldown_sec": 0, "max_open": 3,
                         "entry": {"min_net_bp": 1.0, "baseline_window_sec": 600, "baseline_min_sec": 10},
                         "exit": {"take_profit_bp": 0.5}},
            "execution": {"retry_delay_sec": 0, "paper_latency_hl_ms": 0, "paper_latency_lt_ms": 0,
                          "set_leverage": False, "lock_after_single_leg_sec": 0},
            "web": {"enabled": False},
        }
        if live:
            raw["hyperliquid"] = {"account_address": "0x" + "ab" * 20, "api_private_key": KEY}
            raw["lighter"] = {"account_index": 0, "api_key_index": 0, "api_private_key": KEY}
        for path, value in overrides.items():
            node = raw
            keys = path.split("__")
            for key in keys[:-1]:
                node = node.setdefault(key, {})
            node[keys[-1]] = value
        self.cfg = from_dict(raw)
        self.pairs = {"NVDA": make_pair("NVDA", market_id=15), "AAPL": make_pair("AAPL", market_id=10)}
        self.store = Store(self.tmp.name)
        self.addCleanup(self.store.close)
        holder = {}
        self.hl = hl or PaperBroker(HL, lambda p: holder["e"].hl_feed.book(p.hl.coin), 0, lambda p: float(p.fee_hl))
        self.lt = lt or PaperBroker(LT, lambda p: holder["e"].lt_feed.book(p.lt.market_id), 0, lambda p: float(p.fee_lt))
        engine = Engine(self.cfg, self.pairs, self.hl, self.lt, self.store)
        holder["e"] = engine
        engine.settle_scale = 0.0
        self.engine = engine
        now = self.clock.now
        for symbol in self.pairs:                      # 正常基差 = 0
            for i in range(40):
                engine.baseline.add(symbol, now - 80 + i * 2, 0.0)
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
        self.engine.on_update(HL, pair.hl.coin)

    def stable_lt(self, bid, ask, symbol="NVDA"):
        """Lighter 这个价位已经稳了 1 秒（回看得到），现在还是它。"""
        self.push_lt(bid, ask, symbol=symbol, age_ms=1000, notify=False)
        self.push_lt(bid, ask, symbol=symbol, age_ms=5)

    async def settle(self):
        for _ in range(50):
            if not self.engine._jobs:
                break
            await asyncio.gather(*list(self.engine._jobs), return_exceptions=True)
        await asyncio.sleep(0)

    def trades(self):
        path = os.path.join(self.tmp.name, "trades.csv")
        if not os.path.exists(path):
            return []
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))


class HappyPathTest(EngineCase):
    async def test_open_on_spread_then_close_when_it_converges(self):
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)                    # Entropy 贵 20bp：卖 Entropy、买 Lighter
        await self.settle()
        sym = engine.syms["NVDA"]
        position = sym.position
        self.assertIsNotNone(position)
        self.assertEqual(position.direction, LONG_LT)
        self.assertEqual(position.qty_hl, Decimal("0.499"))             # 50 / 100.11 向下取到 0.001
        self.assertEqual(position.qty_lt, Decimal("0.499"))
        self.assertEqual((position.hl_px, position.lt_px), (100.20, 100.02))   # 卖在买一、买在卖一
        self.assertAlmostEqual(position.signal_entry_bp, 0.18 / 100.11 * 1e4, places=3)
        self.assertAlmostEqual(position.fill_entry_bp, position.signal_entry_bp, places=1)
        self.assertEqual(self.trades(), [])

        self.push_hl(100.01, 100.03)                    # 基差回来了
        await self.settle()
        self.assertIsNone(sym.position)
        rows = self.trades()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        qty = 0.499
        gross = (100.20 - 100.03) * qty + (100.00 - 100.02) * qty
        fee = 0.00009 * (100.20 + 100.03) * qty         # Entropy 开 + 平；Lighter 0
        self.assertAlmostEqual(float(row["gross_usd"]), gross, places=5)
        self.assertAlmostEqual(float(row["fee_usd"]), fee, places=5)
        self.assertAlmostEqual(float(row["net_usd"]), gross - fee, places=5)
        self.assertEqual(row["close_reason"], "take_profit")
        self.assertEqual(row["direction"], LONG_LT)
        self.assertEqual(engine.totals["cycles"], 1)
        self.assertAlmostEqual(engine.daily["net_usd"], gross - fee, places=5)
        self.assertAlmostEqual(engine.totals["volume_entropy_usd"], (100.20 + 100.03) * qty, places=4)
        self.assertEqual(await self.hl.positions(), {})
        self.assertEqual(await self.lt.positions(), {})

    async def test_other_direction(self):
        engine = self.build()
        self.stable_lt(100.20, 100.22)
        self.push_hl(100.00, 100.02)                    # Lighter 贵：买 Entropy、卖 Lighter
        await self.settle()
        position = engine.syms["NVDA"].position
        self.assertEqual(position.direction, LONG_HL)
        self.assertEqual((position.hl_px, position.lt_px), (100.02, 100.20))
        self.assertGreater((await self.hl.positions())["NVDA"].qty, 0)
        self.assertLess((await self.lt.positions())["NVDA"].qty, 0)

    async def test_no_trade_while_spread_is_inside_costs(self):
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.03, 100.05)                    # 只贵 3bp：扣掉穿价和手续费不够
        await self.settle()
        self.assertIsNone(engine.syms["NVDA"].position)
        self.assertEqual(engine.syms["NVDA"].n_sync, 1)
        self.assertEqual(engine.syms["NVDA"].n_raw, 0)

    async def test_structural_offset_is_not_a_signal(self):
        """两家长期差 20bp（正常基差 = 20）：现在也差 20，不是机会。"""
        engine = self.build()
        now = self.clock.now
        engine.baseline._rows.clear()
        engine.baseline._cache.clear()
        for i in range(40):
            engine.baseline.add("NVDA", now - 80 + i * 2, 20.0)
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        self.assertIsNone(engine.syms["NVDA"].position)

    async def test_position_stays_until_net_profit_is_positive(self):
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        self.push_hl(100.19, 100.21)                    # 几乎没动：现在平是亏的
        await self.settle()
        self.assertIsNotNone(engine.syms["NVDA"].position)
        self.assertLess(engine.syms["NVDA"].last["mark"]["net_bp"], 0.5)
        self.assertEqual(self.trades(), [])


class SyncTest(EngineCase):
    async def test_only_synchronised_arrivals_are_evaluated(self):
        engine = self.build()
        base = time.monotonic_ns()
        self.push_lt(100.00, 100.02, age_ms=1000, notify=False)
        self.push_lt(100.00, 100.02, age_ms=5, recv_ns=base)
        self.push_hl(100.20, 100.22, recv_ns=base + 6_000_000)       # 晚到 6ms：不算同步
        await self.settle()
        self.assertEqual(engine.syms["NVDA"].n_sync, 0)
        self.assertIsNone(engine.syms["NVDA"].position)
        self.push_hl(100.20, 100.22, recv_ns=base + 4_000_000)       # 4ms：算
        await self.settle()
        self.assertEqual(engine.syms["NVDA"].n_sync, 1)
        self.assertIsNotNone(engine.syms["NVDA"].position)

    async def test_lagging_entropy_quote_is_a_phantom_signal(self):
        """Lighter 刚跌、Entropy 的行情还是 230ms 前的：看着有 20bp 价差，其实 230ms 前两家是平的。"""
        engine = self.build()
        self.push_lt(100.20, 100.22, age_ms=1000, notify=False)      # 一秒前到刚才：Lighter 也在 100.2
        self.push_lt(100.00, 100.02, age_ms=5)                        # 5ms 前 Lighter 掉下来了
        self.push_hl(100.20, 100.22, age_ms=230)                      # Entropy 这条是 230ms 前的盘口
        await self.settle()
        sym = engine.syms["NVDA"]
        self.assertEqual((sym.n_sync, sym.n_raw, sym.n_phantom, sym.n_fire), (1, 1, 1, 0))
        self.assertIsNone(sym.position)
        self.assertEqual(self.hl.__class__, PaperBroker)
        self.assertEqual(await self.hl.positions(), {})

    async def test_lag_guard_off_trades_on_the_synced_books_only(self):
        """关掉防假同步：只看同步那一刻两边手里的盘口，同样的行情就会开；假信号照样计数。"""
        engine = self.build(strategy__lag_guard=False)
        self.push_lt(100.20, 100.22, age_ms=1000, notify=False)
        self.push_lt(100.00, 100.02, age_ms=5)
        self.push_hl(100.20, 100.22, age_ms=230)
        await self.settle()
        sym = engine.syms["NVDA"]
        self.assertEqual((sym.n_sync, sym.n_raw, sym.n_phantom, sym.n_fire), (1, 1, 1, 1))
        self.assertIsNotNone(sym.position)
        # 平仓也一样：只看现在的口径
        self.push_lt(100.20, 100.22, age_ms=5)
        await self.settle()
        self.assertIsNone(sym.position)
        self.assertEqual(len(self.trades()), 1)

    async def test_no_lookback_means_no_trade(self):
        engine = self.build()
        self.push_lt(100.00, 100.02, age_ms=5)                        # Lighter 只有刚到的这一条，够不到 230ms 前
        self.push_hl(100.20, 100.22, age_ms=230)
        await self.settle()
        sym = engine.syms["NVDA"]
        self.assertEqual((sym.n_raw, sym.n_noalign, sym.n_fire), (1, 1, 0))

    async def test_phantom_profit_does_not_close(self):
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        self.assertIsNotNone(engine.syms["NVDA"].position)
        # Lighter 突然涨到 100.2（5ms 前），Entropy 的行情还停在 230ms 前：看着能赚着平，其实是滞后
        self.push_lt(100.20, 100.22, age_ms=5)
        await self.settle()
        self.assertIsNotNone(engine.syms["NVDA"].position)
        self.assertEqual(self.trades(), [])

    async def test_reconnect_drops_the_lookback(self):
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        self.assertEqual(len(engine.syms["NVDA"].tape), 2)
        engine.lt_feed.stats.connects += 1
        self.push_lt(100.00, 100.02, age_ms=5)
        self.assertEqual(len(engine.syms["NVDA"].tape), 1)


class GateTest(EngineCase):
    async def fire(self, symbol="NVDA"):
        self.stable_lt(100.00, 100.02, symbol=symbol)
        self.push_hl(100.20, 100.22, symbol=symbol)
        await self.settle()
        return self.engine.syms[symbol].position

    async def test_paused(self):
        engine = self.build()
        engine.pause("手动暂停")
        self.assertIsNone(await self.fire())
        engine.resume()
        self.assertIsNotNone(await self.fire())

    async def test_pause_file(self):
        engine = self.build()
        open(self.store.pause_path, "w").close()
        self.assertIsNone(await self.fire())
        self.assertIn("PAUSE", engine.opening_blocked(time.time()))

    async def test_max_open(self):
        engine = self.build(strategy__max_open=1)
        self.assertIsNotNone(await self.fire("NVDA"))
        self.assertIsNone(await self.fire("AAPL"))

    async def test_daily_loss_limit(self):
        engine = self.build(strategy__max_daily_loss_usd=1)
        engine._roll_day(time.time())
        engine.daily["net_usd"] = -1.0
        self.assertIsNone(await self.fire())

    async def test_session_filter(self):
        engine = self.build()
        engine.cfg.strategy.trade_sessions = [s for s in ("rth", "pre", "post", "overnight", "weekend")
                                              if s != us_session(self.clock.now)]
        self.assertIsNone(await self.fire())

    async def test_cooldown_after_close(self):
        engine = self.build(strategy__cooldown_sec=60)
        self.assertIsNotNone(await self.fire())
        self.push_hl(100.01, 100.03)
        await self.settle()
        self.assertIsNone(engine.syms["NVDA"].position)
        self.assertIsNone(await self.fire())                 # 冷却中
        self.assertGreater(engine.syms["NVDA"].cooldown_until, time.time() + 50)

    async def test_hold_ms_needs_a_persisting_signal(self):
        engine = self.build(strategy__entry__hold_ms=40)
        self.assertIsNone(await self.fire())                 # 第一次看到：开始计时
        await asyncio.sleep(0.05)
        self.push_lt(100.00, 100.02, age_ms=5)               # 两家都得有新行情，才又是一个同步样本
        self.push_hl(100.20, 100.22)
        await self.settle()
        self.assertIsNotNone(engine.syms["NVDA"].position)

    async def test_too_small_order(self):
        engine = self.build(strategy__overrides={"NVDA": {"order_usd": 11}})
        self.pairs["NVDA"].lt.min_base = Decimal("5")        # 这个合约最小要 5 个
        self.assertIsNone(await self.fire())
        self.assertIn("最小下单量", engine.syms["NVDA"].last["note"])

    async def test_fixed_mode(self):
        engine = self.build(strategy__entry__mode="fixed", strategy__entry__fixed_entry_bp=15)
        engine.baseline._rows.clear()                        # fixed 不需要正常基差
        engine.baseline._cache.clear()
        self.assertIsNotNone(await self.fire())


class ExecutionTest(EngineCase):
    async def open_with(self, hl_script, lt_script, **overrides):
        self.build(live=True, hl=FakeBroker(HL, hl_script), lt=FakeBroker(LT, lt_script), **overrides)
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        return self.engine.syms["NVDA"]

    async def test_both_legs_fire_with_protected_limits(self):
        sym = await self.open_with([], [])
        self.assertIsNotNone(sym.position)
        hl_order, lt_order = self.hl.orders[0], self.lt.orders[0]
        self.assertEqual((hl_order["buy"], lt_order["buy"]), (False, True))
        self.assertEqual(hl_order["qty"], lt_order["qty"])
        self.assertFalse(hl_order["reduce_only"] or lt_order["reduce_only"])
        # 限价 = 盘口吃到的那一档 ± 20bp：卖单比买一低、买单比卖一高（允许打穿，不是成交价）
        self.assertAlmostEqual(float(hl_order["limit"]), 100.20 * (1 - 0.002), places=6)
        self.assertAlmostEqual(float(lt_order["limit"]), 100.02 * (1 + 0.002), places=6)

    async def test_missing_leg_is_retried_at_the_current_book(self):
        sym = await self.open_with([], [UNFILLED, (FILLED, 100.05)])
        self.assertIsNotNone(sym.position)
        self.assertEqual(len(self.lt.orders), 2)
        self.assertEqual(sym.position.lt_px, 100.05)
        self.assertEqual(sym.lock, "")
        self.assertEqual(self.engine.consecutive_failures, 0)
        self.assertEqual([d["stage"] for d in sym.position.extra["legs"]], ["open", "open", "retry"])

    async def test_partial_fill_is_topped_up(self):
        sym = await self.open_with([], [(PARTIAL, "0.2", 100.02), (FILLED, 100.04)])
        self.assertEqual(sym.position.qty_lt, Decimal("0.499"))
        self.assertEqual(self.lt.orders[1]["qty"], Decimal("0.299"))
        self.assertAlmostEqual(sym.position.lt_px, (0.2 * 100.02 + 0.299 * 100.04) / 0.499, places=6)

    async def test_tiny_mismatch_counts_as_hedged(self):
        sym = await self.open_with([], [(PARTIAL, "0.45", 100.02)])      # 差 0.049 ≈ 4.9 美元 < dust_usd
        self.assertIsNotNone(sym.position)
        self.assertEqual((sym.position.qty_hl, sym.position.qty_lt), (Decimal("0.499"), Decimal("0.45")))
        self.assertEqual(len(self.lt.orders), 1)

    async def test_single_leg_is_locked_and_reported_by_default(self):
        sym = await self.open_with([], [UNFILLED, UNFILLED, UNFILLED])
        self.assertIsNone(sym.position)
        self.assertIn("只成交了一条腿", sym.lock)
        self.assertEqual(len(self.lt.orders), 3)                 # 首发 + 补 2 次
        self.assertEqual(len(self.hl.orders), 1)                 # 默认不反向平掉已成交的那条腿
        self.assertEqual(self.engine.consecutive_failures, 1)
        self.assertEqual(self.engine.totals["abnormal"], 1)
        alert = self.engine.alerts[0]["text"]
        self.assertIn("Entropy 空 0.499", alert)
        self.assertIn("Lighter 空仓", alert)
        self.assertIn("已锁住 NVDA", alert)
        # 锁着：不再开、其它合约照常
        self.push_hl(100.20, 100.22)
        await self.settle()
        self.assertEqual(len(self.hl.orders), 1)
        self.stable_lt(100.00, 100.02, symbol="AAPL")
        self.push_hl(100.20, 100.22, symbol="AAPL")
        await self.settle()
        self.assertIsNotNone(self.engine.syms["AAPL"].position)

    async def test_rejected_leg_is_not_retried(self):
        sym = await self.open_with([], [REJECTED])
        self.assertEqual(len(self.lt.orders), 1)
        self.assertNotEqual(sym.lock, "")

    async def test_unwind_policy_flattens_the_filled_leg(self):
        sym = await self.open_with([FILLED, (FILLED, 100.25)], [UNFILLED, UNFILLED, UNFILLED],
                                   execution__on_single_leg="unwind")
        self.assertIsNone(sym.position)
        self.assertEqual(sym.lock, "")
        self.assertEqual(len(self.hl.orders), 2)
        back = self.hl.orders[1]
        self.assertTrue(back["buy"] and back["reduce_only"])
        self.assertEqual(back["qty"], Decimal("0.499"))
        self.assertEqual(self.hl.pos, {})
        rows = self.trades()
        self.assertEqual(rows[0]["close_reason"], "unwound_single_leg")
        self.assertLess(float(rows[0]["net_usd"]), 0)            # 回滚是真金白银的亏损，照实记

    async def test_both_unfilled_is_just_a_miss(self):
        sym = await self.open_with([UNFILLED], [UNFILLED])
        self.assertIsNone(sym.position)
        self.assertEqual(sym.lock, "")
        self.assertEqual(self.engine.totals["misses"], 1)
        self.assertEqual(self.engine.consecutive_failures, 0)

    async def test_unknown_result_is_never_retried_and_adopts_what_is_really_there(self):
        sym = await self.open_with([], ["unknown_but_filled"])
        self.assertEqual(len(self.lt.orders), 1)                 # 结果不明：不补发
        self.assertEqual(sym.lock, "")
        self.assertIsNotNone(sym.position)
        self.assertTrue(sym.position.adopted)
        self.assertEqual(sym.position.direction, LONG_LT)

    async def test_unknown_result_with_nothing_there_stays_locked_as_single_leg(self):
        sym = await self.open_with([], [UNKNOWN])
        self.assertIsNone(sym.position)
        self.assertIn("结果不明", sym.lock)
        self.assertIn("Entropy 空 0.499", self.engine.alerts[0]["text"])

    async def test_lagging_position_read_cannot_unlock_a_real_single_leg(self):
        self.build(live=True, hl=FakeBroker(HL), lt=FakeBroker(LT, [UNFILLED, UNFILLED, UNFILLED]))
        self.hl.reported = {}                                    # 交易所的持仓读数还没跟上：显示空仓
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        sym = self.engine.syms["NVDA"]
        self.assertNotEqual(sym.lock, "")                        # 成交记录说 Entropy 有 0.499 空单：不信那个「空仓」
        self.assertIn("读数对不上", self.engine.alerts[0]["text"])

    async def test_consecutive_failures_pause_opening_but_not_everything(self):
        self.build(live=True, hl=FakeBroker(HL), lt=FakeBroker(LT, [REJECTED] * 3), strategy__max_consecutive_failures=2)
        for symbol in ("NVDA", "AAPL"):
            self.stable_lt(100.00, 100.02, symbol=symbol)
            self.push_hl(100.20, 100.22, symbol=symbol)
            await self.settle()
        self.assertIn("连续 2 次", self.engine.paused)
        self.assertIn("连续 2 次", self.engine.opening_blocked(time.time()))

    async def test_first_signal_only_prepares_leverage(self):
        sym = await self.open_with([], [], execution__set_leverage=True)
        self.assertIsNone(sym.position)                          # 这次信号已经旧了：只设杠杆，不下单
        self.assertEqual(self.hl.prepared, [("NVDA", 3)])
        self.assertEqual(self.hl.orders, [])
        self.push_hl(100.20, 100.22)
        await self.settle()
        self.assertIsNotNone(sym.position)

    async def test_prepare_failure_backs_off(self):
        hl = FakeBroker(HL)
        hl.fail_prepare = True
        self.build(live=True, hl=hl, lt=FakeBroker(LT), execution__set_leverage=True)
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        sym = self.engine.syms["NVDA"]
        self.assertFalse(sym.prepared)
        self.assertGreater(sym.cooldown_until, time.time() + 100)
        self.assertEqual(hl.orders, [])


class CloseTest(EngineCase):
    async def opened(self, hl_script=None, lt_script=None, **overrides):
        # 开仓两条腿按盘口价成交（卖在买一 100.20、买在卖一 100.02）
        self.build(live=True, hl=FakeBroker(HL, [(FILLED, 100.20)] + list(hl_script or [])),
                   lt=FakeBroker(LT, [(FILLED, 100.02)] + list(lt_script or [])), **overrides)
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        sym = self.engine.syms["NVDA"]
        self.assertIsNotNone(sym.position)
        return sym

    async def converge(self):
        self.push_hl(100.01, 100.03)
        await self.settle()

    async def test_close_orders_are_reduce_only_and_opposite(self):
        sym = await self.opened()
        await self.converge()
        self.assertIsNone(sym.position)
        hl_close, lt_close = self.hl.orders[1], self.lt.orders[1]
        self.assertEqual((hl_close["buy"], lt_close["buy"]), (True, False))
        self.assertTrue(hl_close["reduce_only"] and lt_close["reduce_only"])
        self.assertEqual((hl_close["qty"], lt_close["qty"]), (Decimal("0.499"), Decimal("0.499")))
        self.assertEqual(self.hl.pos, {})
        self.assertEqual(self.lt.pos, {})

    async def test_unclosed_leg_is_retried(self):
        sym = await self.opened(lt_script=[UNFILLED, (FILLED, 99.99)])
        await self.converge()
        self.assertIsNone(sym.position)
        self.assertEqual(len(self.lt.orders), 3)
        self.assertEqual(self.trades()[0]["lt_close_px"], "99.99")

    async def test_one_leg_left_open_is_locked(self):
        sym = await self.opened(lt_script=[UNFILLED, UNFILLED, UNFILLED])
        await self.converge()
        self.assertIn("只平掉了一条腿", sym.lock)
        self.assertEqual((sym.position.qty_hl, sym.position.qty_lt), (Decimal("0"), Decimal("0.499")))
        self.assertIn("Lighter 多 0.499", self.engine.alerts[0]["text"])
        self.assertEqual(self.trades(), [])

    async def test_partial_close_on_both_legs_keeps_managing_the_rest(self):
        sym = await self.opened(hl_script=[(PARTIAL, "0.3", 100.03), UNFILLED, UNFILLED, (FILLED, 100.03)],
                                lt_script=[(PARTIAL, "0.3", 100.00), UNFILLED, UNFILLED, (FILLED, 100.00)])
        await self.converge()
        self.assertEqual(sym.lock, "")
        self.assertEqual((sym.position.qty_hl, sym.position.qty_lt), (Decimal("0.199"), Decimal("0.199")))
        await self.converge()                                    # 下一次信号把剩下的平掉
        self.assertIsNone(sym.position)
        row = self.trades()[0]
        qty = 0.499
        self.assertAlmostEqual(float(row["gross_usd"]), (100.20 - 100.03) * qty + (100.00 - 100.02) * qty, places=5)

    async def test_manual_close_and_unlock(self):
        sym = await self.opened()
        self.assertEqual(self.engine.close_now("AAPL"), "这个合约没有仓位")
        self.assertEqual(self.engine.close_now("NVDA"), "已发出平仓单")
        await self.settle()
        self.assertIsNone(sym.position)
        self.assertEqual(self.trades()[0]["close_reason"], "manual")
        sym.lock = "测试"
        self.hl.reported = {"NVDA": VenuePosition(Decimal("-0.5"), 100.0)}
        self.assertIn("没解锁", await self.engine.unlock("NVDA"))
        self.hl.reported = None
        self.assertIn("已解锁", await self.engine.unlock("NVDA"))
        self.assertEqual(sym.lock, "")

    async def test_stop_loss(self):
        sym = await self.opened(strategy__exit__stop_loss_bp=10)
        self.push_hl(100.40, 100.42)                             # 价差继续拉大 20bp
        await self.settle()
        self.assertIsNone(sym.position)
        self.assertEqual(self.trades()[0]["close_reason"], "stop_loss")
        self.assertLess(float(self.trades()[0]["net_usd"]), 0)

    async def test_timeout_closes_only_within_the_allowed_loss(self):
        sym = await self.opened(strategy__exit__max_hold_sec=60, strategy__exit__timeout_max_loss_bp=5)
        self.push_hl(100.19, 100.21)                             # 没回归：现在平是小亏（约 -3bp）
        await self.settle()
        self.assertIsNotNone(sym.position)                       # 还没到时间
        self.clock.now += 61
        self.push_hl(100.40, 100.42)                             # 到时间了，但亏 20bp > 允许的 5bp：不平
        await self.settle()
        self.assertIsNotNone(sym.position)
        self.push_hl(100.19, 100.21)                             # 亏损回到 5bp 以内：平
        await self.settle()
        self.assertIsNone(sym.position)
        row = self.trades()[0]
        self.assertEqual(row["close_reason"], "timeout")
        self.assertGreaterEqual(float(row["hold_sec"]), 61)


class RestartTest(EngineCase):
    async def test_paper_positions_survive_a_restart(self):
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        saved = engine.syms["NVDA"].position.to_json()
        self.store.close()
        again = self.build_again()
        await again.startup_reconcile()
        self.assertEqual(again.syms["NVDA"].position.to_json(), saved)
        self.assertEqual((await again.hl.positions())["NVDA"].qty, Decimal("-0.499"))
        self.assertEqual((await again.lt.positions())["NVDA"].qty, Decimal("0.499"))

    def build_again(self, hl=None, lt=None):
        store = Store(self.tmp.name)
        self.addCleanup(store.close)
        holder = {}
        hl = hl or PaperBroker(HL, lambda p: holder["e"].hl_feed.book(p.hl.coin), 0, lambda p: float(p.fee_hl))
        lt = lt or PaperBroker(LT, lambda p: holder["e"].lt_feed.book(p.lt.market_id), 0, lambda p: float(p.fee_lt))
        engine = Engine(self.cfg, self.pairs, hl, lt, store)
        holder["e"] = engine
        engine.settle_scale = 0.0
        return engine

    async def test_live_startup_trusts_the_exchange_not_the_file(self):
        self.build(live=True, hl=FakeBroker(HL), lt=FakeBroker(LT))
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        self.assertIsNotNone(self.engine.syms["NVDA"].position)
        self.store.close()

        # 1) 交易所上已经没有了（人手平了）：台账里的丢掉
        again = self.build_again(FakeBroker(HL), FakeBroker(LT))
        await again.startup_reconcile()
        self.assertIsNone(again.syms["NVDA"].position)
        self.assertEqual(again.syms["NVDA"].lock, "")

        # 2) 交易所上有一笔台账里没有的对冲仓：接管
        hl, lt = FakeBroker(HL), FakeBroker(LT)
        hl.pos = {"AAPL": VenuePosition(Decimal("0.14"), 352.6)}
        lt.pos = {"AAPL": VenuePosition(Decimal("-0.14"), 352.7)}
        again = self.build_again(hl, lt)
        await again.startup_reconcile()
        adopted = again.syms["AAPL"].position
        self.assertTrue(adopted.adopted)
        self.assertEqual(adopted.direction, LONG_HL)
        self.assertEqual((adopted.hl_px, adopted.lt_px), (352.6, 352.7))

        # 3) 只有一边有仓 / 两边同向：锁住，不碰
        hl, lt = FakeBroker(HL), FakeBroker(LT)
        hl.pos = {"NVDA": VenuePosition(Decimal("-0.5"), 100.2), "AAPL": VenuePosition(Decimal("0.14"), 352.6)}
        lt.pos = {"AAPL": VenuePosition(Decimal("0.14"), 352.7)}
        again = self.build_again(hl, lt)
        await again.startup_reconcile()
        self.assertNotEqual(again.syms["NVDA"].lock, "")
        self.assertNotEqual(again.syms["AAPL"].lock, "")
        self.assertEqual(hl.orders, [])
        self.assertEqual(len(again.alerts), 2)

    async def test_mode_switch_does_not_reuse_paper_positions(self):
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        self.assertIsNotNone(engine.syms["NVDA"].position)
        self.store.close()
        self.cfg.mode = "live"
        again = self.build_again(FakeBroker(HL), FakeBroker(LT))
        await again.startup_reconcile()
        self.assertIsNone(again.syms["NVDA"].position)

    async def test_status_is_json_serialisable(self):
        import json
        engine = self.build()
        self.stable_lt(100.00, 100.02)
        self.push_hl(100.20, 100.22)
        await self.settle()
        status = engine.status()
        json.dumps(status, default=str)
        row = next(r for r in status["symbols"] if r["symbol"] == "NVDA")
        self.assertEqual(row["position"]["direction"], LONG_LT)
        self.assertEqual(status["mode"], "paper")


class SessionTest(unittest.TestCase):
    def at(self, text):
        from zoneinfo import ZoneInfo
        return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc).timestamp()

    def test_us_sessions(self):
        self.assertEqual(us_session(self.at("2026-12-09 10:00")), "rth")         # 周三盘中
        self.assertEqual(us_session(self.at("2026-12-09 09:29")), "pre")
        self.assertEqual(us_session(self.at("2026-12-09 16:00")), "post")
        self.assertEqual(us_session(self.at("2026-12-09 20:00")), "overnight")
        self.assertEqual(us_session(self.at("2026-12-09 03:59")), "overnight")
        self.assertEqual(us_session(self.at("2026-12-11 19:59")), "post")        # 周五
        self.assertEqual(us_session(self.at("2026-12-11 20:00")), "weekend")
        self.assertEqual(us_session(self.at("2026-12-12 12:00")), "weekend")     # 周六
        self.assertEqual(us_session(self.at("2026-12-13 19:59")), "weekend")     # 周日
        self.assertEqual(us_session(self.at("2026-12-13 20:00")), "overnight")


if __name__ == "__main__":
    unittest.main()
