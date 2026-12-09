import unittest
from decimal import Decimal

from helpers import make_pair

from hedgebot import markets as M


class HlRoundingTest(unittest.TestCase):
    def test_price_keeps_five_significant_figures_and_decimal_cap(self):
        # szDecimals=3 → 最多 3 位小数；5 位有效数字
        self.assertEqual(M.hl_price("129.3549", 3, True), Decimal("129.35"))     # 买：向下
        self.assertEqual(M.hl_price("129.3511", 3, False), Decimal("129.36"))    # 卖：向上
        self.assertEqual(M.hl_price("47.38291", 3, True), Decimal("47.382"))
        self.assertEqual(M.hl_price("47.38211", 3, False), Decimal("47.383"))
        self.assertEqual(M.hl_price("1239.17", 3, True), Decimal("1239.1"))
        self.assertEqual(M.hl_price("0.0123456", 0, True), Decimal("0.012345"))  # 小于 1：前导 0 不算有效数字，但小数位封顶 6
        self.assertEqual(M.hl_price("123456", 3, True), Decimal("123456"))       # 整数价不受限
        self.assertEqual(M.hl_price("85.99", 4, True), Decimal("85.99"))         # szDecimals=4 → 最多 2 位小数
        self.assertEqual(M.hl_price("85.991", 4, False), Decimal("86"))

    def test_price_rounding_never_makes_the_limit_worse(self):
        for raw in ("129.3549", "47.38291", "31.05888", "654.1234", "0.98765432"):
            for sz in (0, 2, 3, 4):
                self.assertLessEqual(M.hl_price(raw, sz, True), Decimal(raw))
                self.assertGreaterEqual(M.hl_price(raw, sz, False), Decimal(raw))

    def test_size_truncates_and_wire_format_has_no_trailing_zeros(self):
        self.assertEqual(M.hl_size("0.3889", 3), Decimal("0.388"))
        self.assertEqual(M.fmt_decimal(Decimal("0.3880")), "0.388")
        self.assertEqual(M.fmt_decimal(Decimal("130.00")), "130")
        self.assertEqual(M.fmt_decimal(Decimal("1E+3")), "1000")
        self.assertEqual(M.fmt_decimal(Decimal("0.00001230")), "0.0000123")

    def test_rejects_garbage(self):
        with self.assertRaises(ValueError):
            M.hl_price("0", 3, True)
        with self.assertRaises(ValueError):
            M.hl_price("1", 9, True)


class LighterRoundingTest(unittest.TestCase):
    def setUp(self):
        self.market = make_pair().lt     # 数量 4 位小数、价格 2 位小数

    def test_price_ticks(self):
        self.assertEqual(M.lt_price_ticks("129.357", self.market, True), (12935, Decimal("129.35")))
        self.assertEqual(M.lt_price_ticks("129.351", self.market, False), (12936, Decimal("129.36")))
        with self.assertRaises(ValueError):
            M.lt_price_ticks("0", self.market, True)
        with self.assertRaises(ValueError):
            M.lt_price_ticks("99999999999", self.market, True)     # 超出 uint32

    def test_base_amount(self):
        self.assertEqual(M.lt_base_amount("0.38889", self.market), (3888, Decimal("0.3888")))
        self.assertEqual(M.lt_base_amount("0.3888", self.market, exact=True), (3888, Decimal("0.3888")))
        with self.assertRaises(ValueError):
            M.lt_base_amount("0.38889", self.market, exact=True)   # 只减仓不能有零头
        with self.assertRaises(ValueError):
            M.lt_base_amount("0.00001", self.market)               # 灰尘

    def test_coarser_supported_decimals_win(self):
        market = make_pair().lt
        market.supported_size_decimals = 2
        self.assertEqual(M.lt_base_amount("0.3888", market), (3800, Decimal("0.38")))
        self.assertEqual(M.lt_qty_step(market), Decimal("0.01"))


class FeeTest(unittest.TestCase):
    BASE = Decimal("0.00045")

    def test_hip3_multiplier_growth_and_rebate(self):
        fee = M.hl_taker_fee
        self.assertEqual(fee("", None, False, self.BASE, Decimal(0)), self.BASE)
        self.assertEqual(fee("io", Decimal(1), False, self.BASE, Decimal(0)), Decimal("0.0009"))      # ×2
        self.assertEqual(fee("io", Decimal(1), True, self.BASE, Decimal(0)), Decimal("0.00009"))      # 再 ×0.1
        self.assertEqual(fee("xyz", Decimal("0.5"), False, self.BASE, Decimal(0)), self.BASE * Decimal("1.5"))
        # Entropy 自返佣按它那一半份额返：×(1 − 返佣/2)，最低 0
        self.assertEqual(fee("io", Decimal(1), True, self.BASE, Decimal("0.6")), Decimal("0.00009") * Decimal("0.7"))
        self.assertEqual(fee("io", Decimal(1), True, self.BASE, Decimal("2")), Decimal(0))
        self.assertEqual(fee("xyz", Decimal(1), True, self.BASE, Decimal("2")), Decimal("0.00009"))   # 返佣只对 io
        self.assertIsNone(fee("io", None, True, self.BASE, Decimal(0)))                               # 缺倍数：不猜

    def test_round_trip_fee_in_bp(self):
        pair = make_pair(fee_hl="0.00009", fee_lt="0")
        self.assertAlmostEqual(pair.fee_round_trip_bp, 1.8)


class PairingTest(unittest.TestCase):
    def _markets(self, hl_px=129.0, lt_px=129.0):
        pair = make_pair()
        pair.hl.mark_px, pair.lt.last_px = hl_px, lt_px
        return {"NVDA": pair.hl}, {"NVDA": pair.lt}

    def test_same_name_pairs_and_qty_step(self):
        hl, lt = self._markets()
        report = M.build_pairs(hl, lt, symbols=[], exclude=[], aliases={}, max_identity_diff_pct=1.5)
        self.assertEqual(list(report.pairs), ["NVDA"])
        self.assertEqual(report.pairs["NVDA"].qty_step, Decimal("0.001"))   # 两家里较粗的步长

    def test_same_name_but_different_price_is_not_the_same_asset(self):
        hl, lt = self._markets(hl_px=1241.1, lt_px=1307.77)
        report = M.build_pairs(hl, lt, symbols=[], exclude=[], aliases={}, max_identity_diff_pct=1.5)
        self.assertEqual(report.pairs, {})
        self.assertIn("NVDA", report.skipped)

    def test_odd_symbol_names_are_not_paired(self):
        # 合约名会拼进面板页面和文件名：交易所给出带引号 / 尖括号之类字符的名字时不配对
        pair = make_pair()
        evil = "NV'DA<x>"
        pair.hl.base = evil
        report = M.build_pairs({evil: pair.hl}, {evil.upper(): pair.lt}, symbols=[], exclude=[], aliases={},
                               max_identity_diff_pct=1.5)
        self.assertEqual(report.pairs, {})
        self.assertEqual(len(report.skipped), 1)

    def test_filters(self):
        hl, lt = self._markets()
        self.assertEqual(M.build_pairs(hl, lt, symbols=["AAPL"], exclude=[], aliases={},
                                       max_identity_diff_pct=1.5).skipped, {"AAPL": "两边没有同名的活跃永续"})
        self.assertIn("NVDA", M.build_pairs(hl, lt, symbols=[], exclude=["nvda"], aliases={},
                                            max_identity_diff_pct=1.5).skipped)
        hl["NVDA"].taker_fee = None
        self.assertIn("NVDA", M.build_pairs(hl, lt, symbols=[], exclude=[], aliases={},
                                            max_identity_diff_pct=1.5).skipped)

    def test_alias(self):
        hl, lt = self._markets()
        hl = {"OAI": hl["NVDA"]}
        lt = {"OPENAI": lt["NVDA"]}
        report = M.build_pairs(hl, lt, symbols=[], exclude=[], aliases={"OAI": "OPENAI"}, max_identity_diff_pct=1.5)
        self.assertEqual(list(report.pairs), ["OAI"])

    def test_common_qty_respects_both_minimums(self):
        pair = make_pair()
        self.assertEqual(pair.common_qty(50, 129.0), Decimal("0.387"))       # 50 / 129 = 0.3876 → 向下到 0.001
        self.assertIsNone(pair.common_qty(4, 129.0))                         # 0.031 < Lighter 最小 0.04
        self.assertIsNone(pair.common_qty(9, 129.0))                         # 名义不到 10 美元
        self.assertIsNone(pair.common_qty(0, 129.0))
        self.assertGreater(pair.min_order_usd(129.0), 10)


class LighterStatusTest(unittest.TestCase):
    def rows(self, **change):
        row = {"market_id": 15, "status": "active", "is_frozen": False, "open_interest": "41776",
               "open_interest_limit": "376648", "market_config": {"force_reduce_only": False}}
        row.update(change)
        return {"order_book_details": [row]}

    def test_orders_that_would_be_refused_are_known_in_advance(self):
        from helpers import make_pair
        from hedgebot.markets import lighter_market_blocks
        pairs = {"NVDA": make_pair("NVDA", market_id=15)}
        self.assertEqual(lighter_market_blocks(self.rows(), pairs), ({}, {}))
        no_trade, no_open = lighter_market_blocks(self.rows(status="inactive"), pairs)
        self.assertEqual((list(no_trade), no_open), (["NVDA"], {}))
        no_trade, no_open = lighter_market_blocks(self.rows(is_frozen=True), pairs)
        self.assertEqual(list(no_trade), ["NVDA"])
        no_trade, no_open = lighter_market_blocks(self.rows(market_config={"force_reduce_only": True}), pairs)
        self.assertEqual((no_trade, list(no_open)), ({}, ["NVDA"]))
        self.assertIn("只允许减仓", no_open["NVDA"])
        no_trade, no_open = lighter_market_blocks(self.rows(open_interest="370000"), pairs)       # 离上限不到 3%
        self.assertIn("上限", no_open["NVDA"])
        no_trade, no_open = lighter_market_blocks({"order_book_details": []}, pairs)               # 合约下架了
        self.assertEqual(list(no_trade), ["NVDA"])
        self.assertEqual(lighter_market_blocks({"code": 500}, pairs), ({}, {}))                    # 读不懂：不下结论


if __name__ == "__main__":
    unittest.main()
