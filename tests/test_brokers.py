import asyncio
import json
import time
import unittest
from decimal import Decimal

from helpers import book, make_pair

from hedgebot.brokers import (FILLED, HL, LT, PARTIAL, REJECTED, UNFILLED, UNKNOWN, PaperBroker, venue_min_ok,
                              venue_qty)
from hedgebot.hl_broker import classify_order_reply, parse_order_status
from hedgebot.config import LighterConfig
from hedgebot.lighter_broker import LighterBroker, _Fills, classify_send

US = 710_001


class HyperliquidReplyTest(unittest.TestCase):
    def _parse(self, statuses, qty="0.4926"):
        kind, reply = classify_order_reply(200, json.dumps(
            {"status": "ok", "response": {"type": "order", "data": {"statuses": statuses}}}))
        self.assertEqual(kind, "accepted")
        return parse_order_status(reply, Decimal(qty))

    def test_filled_partial_unfilled_rejected(self):
        # 形状取自上游实盘记录（io:SNDK 卖出 0.4926）
        self.assertEqual(self._parse([{"filled": {"totalSz": "0.4926", "avgPx": "1623.75", "oid": 77}}]),
                         (FILLED, Decimal("0.4926"), 1623.75, "77", ""))
        outcome = self._parse([{"filled": {"totalSz": "0.2", "avgPx": "1623.75", "oid": 77}}])
        self.assertEqual(outcome[:3], (PARTIAL, Decimal("0.2"), 1623.75))
        outcome = self._parse([{"error": "Order could not immediately match against any resting orders. asset=200002"}])
        self.assertEqual(outcome[0], UNFILLED)
        outcome = self._parse([{"error": "Insufficient margin to place order. asset=200002"}])
        self.assertEqual(outcome[0], REJECTED)
        self.assertIn("Insufficient margin", outcome[4])

    def test_anything_unexpected_is_unknown_never_a_guess(self):
        self.assertEqual(self._parse([{"resting": {"oid": 5}}])[0], UNKNOWN)       # IOC 不该挂着
        self.assertEqual(self._parse([])[0], UNKNOWN)
        self.assertEqual(self._parse([{"filled": {"totalSz": "0", "avgPx": "1", "oid": 1}}])[0], UNKNOWN)
        self.assertEqual(self._parse([{"filled": {"avgPx": "1"}}])[0], UNKNOWN)
        self.assertEqual(self._parse([{"filled": {}}, {"filled": {}}])[0], UNKNOWN)
        self.assertEqual(parse_order_status({"response": {"type": "default"}}, Decimal(1))[0], UNKNOWN)

    def test_http_classification(self):
        self.assertEqual(classify_order_reply(200, '{"status":"err","response":"Must deposit before performing actions"}')[0],
                         "refused")
        self.assertEqual(classify_order_reply(429, None)[0], "refused")
        self.assertEqual(classify_order_reply(422, "bad")[0], "refused")
        for status in (408, 500, 502, 504):
            self.assertEqual(classify_order_reply(status, None)[0], "unknown")
        self.assertEqual(classify_order_reply(200, "<html>")[0], "unknown")
        self.assertEqual(classify_order_reply(200, '{"status":"weird"}')[0], "unknown")
        self.assertEqual(classify_order_reply(302, "")[0], "unknown")


class LighterSendTest(unittest.TestCase):
    def test_classification(self):
        ok = json.dumps({"code": 200, "tx_hash": "abc"}).encode()
        self.assertEqual(classify_send(200, ok, "abc")[0], "accepted")
        self.assertEqual(classify_send(200, ok, "other")[0], "unknown")            # hash 对不上：不当成功
        self.assertEqual(classify_send(200, json.dumps({"code": 200}).encode(), "abc")[0], "unknown")
        kind, note = classify_send(400, json.dumps({"code": 21104, "message": "invalid nonce"}).encode(), "abc")
        self.assertEqual(kind, "refused")
        self.assertIn("nonce", note)
        self.assertEqual(classify_send(429, b"", "abc")[0], "refused")
        self.assertEqual(classify_send(200, json.dumps({"code": 23000, "message": "Too Many Requests!"}).encode(), "abc")[0],
                         "refused")
        self.assertEqual(classify_send(503, b"", "abc")[0], "unknown")
        self.assertEqual(classify_send(200, b"not json", "abc")[0], "unknown")
        self.assertEqual(classify_send(200, json.dumps({"code": 29501}).encode(), "abc")[0], "unknown")   # 内部错误段
        self.assertEqual(classify_send(400, ok, "abc")[0], "unknown")              # 4xx 却 code 200


def trade(trade_id, client, size, usd, *, buy=True, market=15, **extra):
    row = {"trade_id": trade_id, "market_id": market, "size": size, "usd_amount": usd, "is_maker_ask": buy}
    if buy:
        row.update({"bid_account_id": US, "bid_client_id": client, "ask_account_id": 9, "ask_client_id": 77})
    else:
        row.update({"ask_account_id": US, "ask_client_id": client, "bid_account_id": 9, "bid_client_id": 77})
        row["is_maker_ask"] = False
    row.update(extra)
    return row


class LighterFillsTest(unittest.TestCase):
    def test_sums_pushed_trades_once_and_only_for_registered_orders(self):
        fills = _Fills(US)
        fills.register(42)
        fills.record({"15": [trade(1, 42, "1.0", "76.514"), trade(1, 42, "1.0", "76.514")]})   # 重复推送只算一次
        fills.record({"15": [trade(2, 42, "1.573", "120.356522")], "24": [trade(3, 43, "9", "9")]})
        size, value, fee = fills.total(42, 15, True, 0)
        self.assertEqual((size, value, fee), (Decimal("2.573"), Decimal("196.870522"), 0.0))
        self.assertEqual(fills.total(43, 24, True, 0)[0], Decimal(0))      # 没登记过的订单不记
        self.assertEqual(fills.total(42, 15, False, 0)[0], Decimal(0))     # 方向对不上
        self.assertEqual(fills.total(42, 16, True, 0)[0], Decimal(0))      # 市场对不上
        fills.forget(42)
        self.assertEqual(fills.total(42, 15, True, 0)[0], Decimal(0))

    def test_fee_from_trade_or_unknown_for_paying_accounts(self):
        fills = _Fills(US)
        fills.register(1)
        fills.record([trade(1, 1, "1", "100", taker_fee=200)])             # 0.02%
        self.assertAlmostEqual(fills.total(1, 15, True, None)[2], 0.02)
        fills.register(2)
        fills.record([trade(2, 2, "1", "100")])                            # 费率字段缺省
        self.assertEqual(fills.total(2, 15, True, 0)[2], 0.0)              # 0 费率账户：缺省 = 0
        self.assertIsNone(fills.total(2, 15, True, 350)[2])                # 付费账户：不下结论
        self.assertIsNone(fills.total(2, 15, True, None)[2])

    def test_sell_side_and_garbage(self):
        fills = _Fills(US)
        fills.register(5)
        fills.record({"15": [trade(1, 5, "0.4", "51.6", buy=False), {"junk": 1}, "x", trade(2, 5, "bad", "1", buy=False)]})
        self.assertEqual(fills.total(5, 15, False, 0)[0], Decimal("0.4"))
        fills.record(None)
        fills.record("nonsense")


class LighterBudgetTest(unittest.IsolatedAsyncioTestCase):
    """Lighter RH 标准账户：REST 一共 60 个 / 分钟（sendTx 也算）、下单 40 笔 / 分钟。额度不够就说没准备好，上层不发单。"""

    def make(self):
        broker = LighterBroker(LighterConfig(account_index=7, api_key_index=3, api_private_key="cd" * 40),
                               {"NVDA": make_pair()})
        broker._nonce, broker._nonce_dirty = 12, False
        return broker

    async def test_ready_needs_a_clean_nonce(self):
        broker = self.make()
        self.assertEqual(broker.why_not_ready(), "")
        broker._nonce_dirty = True
        self.assertIn("nonce", broker.why_not_ready())
        broker._nonce_dirty = False
        async with broker._tx_lock:
            self.assertIn("上一笔", broker.why_not_ready())

    async def test_request_budget_keeps_room_for_one_order_and_its_confirmation(self):
        broker = self.make()
        self.assertEqual((broker.rest_limit, broker.tx_limit, broker.headroom()), (60, 40, 60))
        for _ in range(50):
            broker._spend()
        self.assertEqual((broker.why_not_ready(), broker.headroom()), ("", 10))
        broker._spend()
        self.assertIn("限频额度", broker.why_not_ready())
        broker._requests.clear()
        for _ in range(38):
            broker._spend(tx=True)
        self.assertEqual(broker.why_not_ready(), "")
        broker._spend(tx=True)
        self.assertIn("已经下了 39 笔", broker.why_not_ready())

    async def test_budget_rolls_over_after_a_minute_and_429_backs_off(self):
        broker = self.make()
        old = time.monotonic() - 61
        broker._requests.extend([old] * 60)
        broker._txs.extend([old] * 40)
        self.assertEqual((broker.why_not_ready(), broker.headroom()), ("", 60))
        broker._limited()
        self.assertIn("刚被限频", broker.why_not_ready())
        self.assertEqual(broker.headroom(), 0)
        self.assertEqual(broker.stats["rate_limited"], 1)


class PaperBrokerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pair = make_pair()
        self.books = {HL: book([(129.00, 0.5)], [(129.10, 0.5)]),
                      LT: book([(129.00, 0.2), (128.90, 1.0)], [(129.05, 0.2), (129.20, 1.0)])}
        self.hl = PaperBroker(HL, lambda pair: self.books[HL], 0, lambda pair: 0.00009)
        self.lt = PaperBroker(LT, lambda pair: self.books[LT], 0, lambda pair: 0.0)

    async def test_fills_walk_the_book_inside_the_limit(self):
        r = await self.lt.place_ioc(self.pair, True, Decimal("0.5"), Decimal("129.30"), False)
        self.assertEqual(r.status, FILLED)
        self.assertAlmostEqual(r.avg_px, (129.05 * 0.2 + 129.20 * 0.3) / 0.5)
        self.assertEqual(r.fee_usd, 0.0)
        self.assertEqual((await self.lt.positions())["NVDA"].qty, Decimal("0.5"))

    async def test_limit_stops_the_walk(self):
        r = await self.lt.place_ioc(self.pair, True, Decimal("0.5"), Decimal("129.10"), False)
        self.assertEqual((r.status, r.filled_qty), (PARTIAL, Decimal("0.2")))
        r = await self.lt.place_ioc(self.pair, False, Decimal("0.5"), Decimal("129.01"), False)
        self.assertEqual(r.status, UNFILLED)

    async def test_entropy_top_only_book_cannot_fill_beyond_the_top(self):
        r = await self.hl.place_ioc(self.pair, False, Decimal("0.8"), Decimal("128.00"), False)
        self.assertEqual((r.status, r.filled_qty), (PARTIAL, Decimal("0.5")))
        self.assertAlmostEqual(r.fee_usd, 0.00009 * 0.5 * 129.00)

    async def test_reduce_only_never_flips(self):
        await self.hl.place_ioc(self.pair, False, Decimal("0.3"), Decimal("128"), False)        # 空 0.3
        r = await self.hl.place_ioc(self.pair, True, Decimal("0.5"), Decimal("130"), True)      # 只减仓买 0.5
        self.assertEqual(r.filled_qty, Decimal("0.3"))
        self.assertEqual(await self.hl.positions(), {})
        r = await self.hl.place_ioc(self.pair, True, Decimal("0.5"), Decimal("130"), True)
        self.assertEqual(r.status, REJECTED)
        r = await self.hl.place_ioc(self.pair, False, Decimal("0.1"), Decimal("128"), True)     # 空仓时只减仓卖
        self.assertEqual(r.status, REJECTED)

    async def test_missing_book(self):
        self.books[HL] = None
        r = await self.hl.place_ioc(self.pair, True, Decimal("0.1"), Decimal("130"), False)
        self.assertEqual(r.status, UNFILLED)

    async def test_latency_is_simulated(self):
        slow = PaperBroker(LT, lambda pair: self.books[LT], 60, lambda pair: 0.0)
        started = asyncio.get_running_loop().time()
        r = await slow.place_ioc(self.pair, True, Decimal("0.1"), Decimal("130"), False)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.055)
        self.assertGreaterEqual(r.done_ms, 55)


class SizingTest(unittest.TestCase):
    def test_venue_steps_and_minimums(self):
        pair = make_pair()                       # Entropy 3 位小数，Lighter 4 位
        self.assertEqual(venue_qty(pair, HL, Decimal("0.38889")), Decimal("0.388"))
        self.assertEqual(venue_qty(pair, LT, Decimal("0.38889")), Decimal("0.3888"))
        self.assertTrue(venue_min_ok(pair, HL, Decimal("0.08"), 129.0))
        self.assertFalse(venue_min_ok(pair, HL, Decimal("0.07"), 129.0))     # 不到 10 美元
        self.assertFalse(venue_min_ok(pair, LT, Decimal("0.03"), 500.0))     # 小于最小数量 0.04
        self.assertFalse(venue_min_ok(pair, LT, Decimal("0"), 129.0))


if __name__ == "__main__":
    unittest.main()
