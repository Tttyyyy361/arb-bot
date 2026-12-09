import os
import tempfile
import unittest
from decimal import Decimal

import helpers  # noqa: F401

from hedgebot.config import ConfigError, from_dict, load

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDRESS = "0x" + "ab" * 20
KEY = "11" * 32


class ConfigTest(unittest.TestCase):
    def test_example_file_is_valid_paper_config_with_empty_credentials(self):
        cfg = load(os.path.join(ROOT, "config.example.yaml"))
        self.assertEqual(cfg.mode, "paper")
        self.assertFalse(cfg.live)
        self.assertFalse(cfg.hyperliquid.complete)
        self.assertFalse(cfg.lighter.complete)
        self.assertEqual(cfg.hyperliquid.api_private_key, "")       # 示例里不许带任何密钥
        self.assertEqual(cfg.lighter.api_private_key, "")
        self.assertEqual(cfg.web.token, "")
        self.assertEqual(cfg.web.host, "127.0.0.1")
        self.assertEqual(cfg.execution.on_single_leg, "hold")
        self.assertEqual(cfg.strategy.sync_ms, 5)
        self.assertTrue(cfg.strategy.lag_guard)

    def test_defaults_when_file_is_empty(self):
        cfg = from_dict({})
        self.assertEqual((cfg.mode, cfg.strategy.order_usd, cfg.strategy.entry.mode), ("paper", 50, "auto"))
        self.assertEqual(cfg.hyperliquid.dexes, ["io"])
        self.assertTrue(cfg.strategy.lag_guard)
        self.assertFalse(from_dict({"strategy": {"lag_guard": False}}).strategy.lag_guard)

    def test_live_needs_every_credential(self):
        with self.assertRaises(ConfigError):
            from_dict({"mode": "live"})
        with self.assertRaises(ConfigError):
            from_dict({"mode": "live", "hyperliquid": {"account_address": ADDRESS, "api_private_key": KEY}})
        cfg = from_dict({"mode": "live",
                         "hyperliquid": {"account_address": ADDRESS.upper().replace("0X", "0x"), "api_private_key": KEY},
                         "lighter": {"account_index": 0, "api_key_index": 0, "api_private_key": KEY}})
        self.assertTrue(cfg.live)
        self.assertEqual(cfg.hyperliquid.account_address, ADDRESS)       # 一律小写

    def test_zero_indexes_are_real_values_not_missing(self):
        lighter = from_dict({"lighter": {"account_index": 0, "api_key_index": 0, "api_private_key": KEY}}).lighter
        self.assertEqual((lighter.account_index, lighter.api_key_index), (0, 0))
        self.assertTrue(lighter.complete)
        self.assertFalse(from_dict({"lighter": {"api_key_index": 0, "api_private_key": KEY}}).lighter.complete)

    def test_unquoted_hex_in_yaml_is_caught(self):
        # 不加引号的 0x… 会被 YAML 读成整数（前导 0 也丢了）：不猜，直接报错让人去加引号
        for body in ("hyperliquid:\n  account_address: 0x00000000000000000000000000000000000000ab\n",
                     "hyperliquid:\n  api_private_key: 0x00aa11111111111111111111111111111111111111111111111111111111bb\n",
                     "lighter:\n  api_private_key: 0x1111111111111111111111111111111111111111111111111111111111111111\n"):
            with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
                f.write(body)
                path = f.name
            try:
                with self.assertRaises(ConfigError) as caught:
                    load(path)
                self.assertIn("引号", str(caught.exception))
                self.assertNotIn("1111111111", str(caught.exception))      # 报错里不回显密钥
            finally:
                os.unlink(path)
        quoted = from_dict({"hyperliquid": {"api_private_key": "0x" + KEY}})
        self.assertEqual(quoted.hyperliquid.api_private_key, "0x" + KEY)

    def test_environment_overrides_credentials(self):
        os.environ["HEDGE_HL_API_PRIVATE_KEY"] = KEY
        os.environ["HEDGE_LIGHTER_ACCOUNT_INDEX"] = "710001"
        try:
            cfg = from_dict({"hyperliquid": {"api_private_key": "from-file"}})
            self.assertEqual(cfg.hyperliquid.api_private_key, KEY)
            self.assertEqual(cfg.lighter.account_index, 710001)
        finally:
            del os.environ["HEDGE_HL_API_PRIVATE_KEY"]
            del os.environ["HEDGE_LIGHTER_ACCOUNT_INDEX"]

    def test_out_of_range_values_are_rejected(self):
        bad = [
            {"mode": "real"},
            {"strategy": {"order_usd": 5}},
            {"strategy": {"leverage": 2.5}},
            {"strategy": {"leverage": 0}},
            {"strategy": {"sync_ms": 0}},
            {"strategy": {"trade_sessions": ["lunch"]}},
            {"strategy": {"entry": {"mode": "magic"}}},
            {"strategy": {"entry": {"baseline_min_sec": 5000, "baseline_window_sec": 600}}},
            {"strategy": {"overrides": {"NVDA": {"leverage": 9}}}},
            {"strategy": {"overrides": {"NVDA": {"min_net_bp": "x"}}}},
            {"execution": {"on_single_leg": "pray"}},
            {"execution": {"ioc_slippage_bp": 0}},
            {"hyperliquid": {"entropy_self_rebate": 3}},
            {"hyperliquid": {"margin_mode": "portfolio"}},
            {"lighter": {"api_key_index": 255, "account_index": 1, "api_private_key": KEY}},
            {"lighter": {"account_index": "abc"}},
            {"web": {"port": 0}},
        ]
        for raw in bad:
            with self.assertRaises(ConfigError, msg=str(raw)):
                from_dict(raw)

    def test_overrides_and_negative_thresholds(self):
        cfg = from_dict({"strategy": {"entry": {"min_net_bp": -2, "mode": "fixed", "fixed_entry_bp": -3},
                                      "overrides": {"nvda": {"min_net_bp": 1.5, "order_usd": 100}}}})
        self.assertEqual(cfg.strategy.entry.min_net_bp, -2)
        self.assertEqual(cfg.strategy.entry.fixed_entry_bp, -3)
        self.assertEqual(cfg.strategy.for_symbol("NVDA", "min_net_bp", 9), 1.5)
        self.assertEqual(cfg.strategy.for_symbol("AAPL", "min_net_bp", 9), 9)
        self.assertEqual(cfg.strategy.for_symbol("NVDA", "order_usd", 50), 100)

    def test_rebate_and_dex_aliases(self):
        cfg = from_dict({"hyperliquid": {"dexes": "io, main", "entropy_self_rebate": 0.6}})
        self.assertEqual(cfg.hyperliquid.dexes, ["io", ""])
        self.assertEqual(cfg.hyperliquid.entropy_self_rebate, Decimal("0.6"))


if __name__ == "__main__":
    unittest.main()
