import unittest

from helpers import book

from hedgebot.book import LONG_HL, LONG_LT, LocalBook, make_quote, mid_basis_bp


class LocalBookTest(unittest.TestCase):
    def test_incremental_updates_delete_and_overwrite(self):
        b = LocalBook()
        b.replace([(100.0, 1.0), (99.0, 2.0)], [(101.0, 1.0), (102.0, 3.0)])
        self.assertEqual(b.top(), (100.0, 101.0))
        b.apply([(100.0, 0.0)], [(101.0, 5.0), (100.5, 0.2)])   # 删买一；改卖一的量；插一档更优的卖价
        self.assertEqual(b.top(), (99.0, 100.5))
        self.assertEqual(b.asks[101.0], 5.0)
        b.apply([(99.0, 0)], [])
        self.assertIsNone(b.top())           # 买盘空了 = 不可用

    def test_crossed_book_is_unusable(self):
        b = book([(101.0, 1)], [(100.0, 1)])
        self.assertIsNone(b.top())
        self.assertIsNone(b.mid())

    def test_walk_uses_depth_and_refuses_when_too_thin(self):
        b = book([(100.0, 1.0), (99.0, 1.0)], [(101.0, 1.0), (103.0, 1.0)])
        self.assertAlmostEqual(b.buy_avg(1.5), (101.0 * 1 + 103.0 * 0.5) / 1.5)
        self.assertAlmostEqual(b.sell_avg(2.0), 99.5)
        self.assertEqual(b.buy_worst(1.5), 103.0)
        self.assertEqual(b.sell_worst(0.5), 100.0)
        self.assertIsNone(b.buy_avg(2.5))    # 深度不够：不把滑点当 0
        self.assertIsNone(b.sell_worst(3))

    def test_top_only_book_replaces_whole_side(self):
        b = LocalBook()
        b.set_top((100.0, 2.0), (100.1, 3.0))
        b.set_top((100.2, 1.0), (100.3, 1.0))     # 旧顶档不能留成第二档
        self.assertEqual(len(b.bids), 1)
        self.assertEqual(b.top(), (100.2, 100.3))
        self.assertIsNone(b.buy_avg(2.0))


class QuoteTest(unittest.TestCase):
    def test_formulas(self):
        hl = book([(100.10, 10)], [(100.20, 10)])    # Entropy 贵
        lt = book([(99.90, 10)], [(100.00, 10)])
        q = make_quote(hl, lt, 1.0)
        ref = (100.15 + 99.95) / 2
        self.assertAlmostEqual(q.basis_bp, (100.15 - 99.95) / ref * 1e4)
        # 多 Lighter 空 Entropy：卖 Entropy 100.10、买 Lighter 100.00
        self.assertAlmostEqual(q.entry_bp(LONG_LT), (100.10 - 100.00) / ref * 1e4)
        # 反方向：卖 Lighter 99.90、买 Entropy 100.20 —— 必然是负的
        self.assertAlmostEqual(q.entry_bp(LONG_HL), (99.90 - 100.20) / ref * 1e4)
        # 两个方向的开仓价差之和 = −(两家点差之和)
        self.assertAlmostEqual(q.entry_bp(LONG_LT) + q.entry_bp(LONG_HL), -(0.10 + 0.10) / ref * 1e4)
        # 平仓穿价 = 两家各半个点差
        self.assertAlmostEqual(q.exit_cross_bp(LONG_LT), (0.05 + 0.05) / ref * 1e4)
        self.assertEqual(q.open_prices(LONG_LT), (100.10, 100.00))
        self.assertEqual(q.close_prices(LONG_LT), (100.20, 99.90))
        self.assertEqual(q.open_prices(LONG_HL), (100.20, 99.90))
        self.assertEqual(q.close_prices(LONG_HL), (100.10, 100.00))

    def test_none_when_any_side_is_too_thin(self):
        hl = book([(100.10, 0.5)], [(100.20, 10)])
        lt = book([(99.90, 10)], [(100.00, 10)])
        self.assertIsNone(make_quote(hl, lt, 1.0))
        self.assertIsNotNone(make_quote(hl, lt, 0.5))
        self.assertIsNone(make_quote(hl, LocalBook(), 0.5))
        self.assertIsNone(mid_basis_bp(hl, LocalBook()))


if __name__ == "__main__":
    unittest.main()
