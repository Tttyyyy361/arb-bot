import unittest
from decimal import Decimal

from helpers import book

from hedgebot.book import LONG_HL, LONG_LT, make_quote
from hedgebot.strategy import (EntryRules, ExitRules, Position, entry_view, entry_views, exit_reason,
                               fill_entry_bp, gross_usd, mark_position, pick_entry)

FEES = 1.8


def quote(hl_bid, hl_ask, lt_bid, lt_ask, qty=1.0):
    return make_quote(book([(hl_bid, 100)], [(hl_ask, 100)]), book([(lt_bid, 100)], [(lt_ask, 100)]), qty)


class EntryTest(unittest.TestCase):
    def test_net_to_normal_sign_for_both_directions(self):
        q = quote(100.10, 100.12, 100.00, 100.02)       # Entropy 比 Lighter 贵约 10bp，两家点差各 2bp
        ref = q.ref
        lt = entry_view(q, LONG_LT, FEES, 3.0, EntryRules())
        self.assertAlmostEqual(lt.entry_bp, (100.10 - 100.02) / ref * 1e4)
        self.assertAlmostEqual(lt.exit_cross_bp, (0.01 + 0.01) / ref * 1e4)
        self.assertAlmostEqual(lt.net_zero_bp, lt.entry_bp - lt.exit_cross_bp - FEES)
        self.assertAlmostEqual(lt.net_normal_bp, lt.net_zero_bp - 3.0)       # 多 Lighter：正常基差是收不回来的
        hl = entry_view(q, LONG_HL, FEES, 3.0, EntryRules())
        self.assertAlmostEqual(hl.net_normal_bp, hl.net_zero_bp + 3.0)       # 反方向：符号相反
        self.assertTrue(lt.ok)
        self.assertFalse(hl.ok)
        self.assertIs(pick_entry([lt, hl]), lt)

    def test_prediction_equals_realised_pnl_when_basis_returns_to_normal(self):
        """开仓时算的「回到正常净收益」= 基差真的回到正常、点差不变时，按成交价算出来的净利。"""
        normal_bp = 3.0
        q_open = quote(100.10, 100.12, 100.00, 100.02)
        view = entry_view(q_open, LONG_LT, FEES, normal_bp, EntryRules())
        # 平仓时：基差回到 3bp（Entropy 中间价 = Lighter 中间价 × (1 + 3bp)），点差不变
        lt_mid = 100.01
        hl_mid = lt_mid + normal_bp / 1e4 * q_open.ref
        q_close = quote(hl_mid - 0.01, hl_mid + 0.01, lt_mid - 0.01, lt_mid + 0.01)
        hl_open, lt_open = q_open.open_prices(LONG_LT)
        hl_close, lt_close = q_close.close_prices(LONG_LT)
        gross = gross_usd(LONG_LT, 1.0, 1.0, hl_open, lt_open, hl_close, lt_close)
        realised_bp = gross / q_open.ref * 1e4 - FEES
        self.assertAlmostEqual(realised_bp, view.net_normal_bp, places=3)

    def test_auto_mode_gates(self):
        q = quote(100.10, 100.12, 100.00, 100.02)
        self.assertEqual(entry_view(q, LONG_LT, FEES, None, EntryRules()).why, "正常基差还没攒够")
        self.assertFalse(entry_view(q, LONG_LT, FEES, 6.0, EntryRules(min_net_bp=1.0)).ok)       # 偏离不够
        self.assertTrue(entry_view(q, LONG_LT, FEES, 6.0, EntryRules(min_net_bp=-2.0)).ok)
        # 相对正常基差偏离够了，但开仓价差本身不是正的：默认不开
        cheap = quote(99.99, 100.01, 100.00, 100.02)          # Entropy 略便宜；正常基差 −12bp → 现在相对偏贵
        v = entry_view(cheap, LONG_LT, FEES, -12.0, EntryRules())
        self.assertGreater(v.net_normal_bp, 1.0)
        self.assertFalse(v.ok)
        self.assertIn("不为正", v.why)
        self.assertTrue(entry_view(cheap, LONG_LT, FEES, -12.0, EntryRules(require_positive_spread=False)).ok)
        # 更严的口径：收敛到 0 也得为正
        q2 = quote(100.03, 100.05, 100.00, 100.02)            # 开仓价差 +1bp，但收敛到 0 是亏的
        self.assertTrue(entry_view(q2, LONG_LT, FEES, -5.0, EntryRules()).ok)
        self.assertFalse(entry_view(q2, LONG_LT, FEES, -5.0, EntryRules(require_positive_net_to_zero=True)).ok)

    def test_absurd_spread_is_refused(self):
        q = quote(101.50, 101.52, 100.00, 100.02)             # 150bp：多半是一边冻住了
        v = entry_view(q, LONG_LT, FEES, 0.0, EntryRules(max_entry_bp=80))
        self.assertFalse(v.ok)
        self.assertIn("超过上限", v.why)

    def test_fixed_mode_ignores_baseline(self):
        q = quote(100.10, 100.12, 100.00, 100.02)             # 开仓价差约 8bp
        self.assertTrue(entry_view(q, LONG_LT, FEES, None, EntryRules(mode="fixed", fixed_entry_bp=7.5)).ok)
        self.assertFalse(entry_view(q, LONG_LT, FEES, None, EntryRules(mode="fixed", fixed_entry_bp=8.5)).ok)
        # 负门槛下两个方向可能同时够：选超过门槛最多的
        views = entry_views(q, FEES, None, EntryRules(mode="fixed", fixed_entry_bp=-20))
        self.assertTrue(all(v.ok for v in views))
        self.assertEqual(pick_entry(views).direction, LONG_LT)
        self.assertIsNone(pick_entry(entry_views(q, FEES, None, EntryRules(mode="fixed", fixed_entry_bp=50))))


class PositionTest(unittest.TestCase):
    def _position(self, direction=LONG_LT):
        return Position(id="t", symbol="NVDA", direction=direction, qty_hl=Decimal("2"), qty_lt=Decimal("2"),
                        hl_px=100.10, lt_px=100.02, open_fee_usd=0.018, opened_at=1000.0)

    def test_fill_entry_bp(self):
        self.assertAlmostEqual(fill_entry_bp(LONG_LT, 100.10, 100.02), 0.08 / 100.06 * 1e4)
        self.assertAlmostEqual(fill_entry_bp(LONG_HL, 100.10, 100.02), -0.08 / 100.06 * 1e4)

    def test_mark_uses_quantities_and_all_fees(self):
        position = self._position()
        q = quote(100.03, 100.05, 100.01, 100.03, qty=2.0)     # 基差收敛了
        mark = mark_position(position, q, 0.00009, 0.0)
        # 平仓：买回 Entropy 100.05、卖出 Lighter 100.01
        gross = (100.10 - 100.05) * 2 + (100.01 - 100.02) * 2
        self.assertAlmostEqual(mark.gross_usd, gross)
        self.assertAlmostEqual(mark.close_fee_usd, 0.00009 * 100.05 * 2)
        self.assertAlmostEqual(mark.net_usd, gross - 0.018 - 0.00009 * 100.05 * 2)
        self.assertAlmostEqual(mark.net_bp, mark.net_usd / position.notional * 1e4)

    def test_mark_reverse_direction(self):
        position = self._position(LONG_HL)                      # Entropy 多 @100.10，Lighter 空 @100.02
        q = quote(100.20, 100.22, 100.00, 100.02, qty=2.0)
        mark = mark_position(position, q, 0.0, 0.0)
        self.assertAlmostEqual(mark.gross_usd, (100.20 - 100.10) * 2 + (100.02 - 100.02) * 2)

    def test_uneven_legs_are_converted_by_their_own_quantity(self):
        position = self._position()
        position.qty_lt = Decimal("1.9")
        q = quote(100.03, 100.05, 100.01, 100.03, qty=2.0)
        mark = mark_position(position, q, 0.0, 0.0)
        self.assertAlmostEqual(mark.gross_usd, (100.10 - 100.05) * 2 + (100.01 - 100.02) * 1.9)

    def test_json_round_trip(self):
        position = self._position()
        position.extra = {"legs": [{"v": "hl", "buy": False, "qty": "2", "px": 100.1}]}
        again = Position.from_json(position.to_json())
        self.assertEqual(again, position)
        bad = position.to_json()
        bad["direction"] = "sideways"
        with self.assertRaises(ValueError):
            Position.from_json(bad)


class ExitTest(unittest.TestCase):
    def test_rules(self):
        rules = ExitRules(take_profit_bp=0.5, stop_loss_bp=30, max_hold_sec=600, timeout_max_loss_bp=5)
        self.assertEqual(exit_reason(0.5, 10, rules), "take_profit")
        self.assertIsNone(exit_reason(0.49, 10, rules))
        self.assertEqual(exit_reason(-30, 10, rules), "stop_loss")
        self.assertIsNone(exit_reason(-29.9, 10, rules))
        self.assertEqual(exit_reason(-4, 600, rules), "timeout")
        self.assertIsNone(exit_reason(-6, 600, rules))          # 超时了但亏得比允许的多：继续等
        self.assertIsNone(exit_reason(-4, 599, rules))

    def test_disabled_rules_never_fire(self):
        rules = ExitRules(take_profit_bp=0.5)
        self.assertIsNone(exit_reason(-500, 10 ** 9, rules))


if __name__ == "__main__":
    unittest.main()
