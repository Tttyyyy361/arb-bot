import json
import os
import stat
import tempfile
import unittest

import helpers  # noqa: F401

from hedgebot import hl_sign
from hedgebot.config import ConfigError, Secrets, Settings, redact

KEY = "11" * 32
AGENT = hl_sign.address_of(KEY)
OWNER = "0x" + "ab" * 20


class SettingsTest(unittest.TestCase):
    def test_defaults_are_paper_and_conservative(self):
        s = Settings()
        self.assertEqual((s.mode, s.symbol, s.sync_ms, s.lag_guard, s.exec_mode), ("paper", "", 5.0, True, "hl_first"))
        self.assertEqual((s.profit_bp, s.order_usd, s.max_units, s.baseline_samples), (1.0, 50.0, 10, 1000))

    def test_validation(self):
        s = Settings()
        changes = s.validated({"profit_bp": "-2.5", "max_units": 30, "symbol": " nvda ", "lag_guard": 0,
                               "exec_mode": "both", "nonsense": 1})
        self.assertEqual(changes, {"profit_bp": -2.5, "max_units": 30, "symbol": "NVDA", "lag_guard": False,
                                   "exec_mode": "both"})
        s.apply(changes)
        self.assertEqual((s.profit_bp, s.max_units, s.symbol), (-2.5, 30, "NVDA"))
        for bad in ({"order_usd": 5}, {"max_units": 2.5}, {"max_units": 0}, {"profit_bp": "abc"}, {"mode": "real"},
                    {"symbol": "NV'DA<x>"}, {"fee_rebate_pct": 120}, {"sync_ms": float("nan")}):
            with self.assertRaises(ConfigError):
                s.validated(bad)

    def test_round_trip_and_one_bad_field_does_not_spoil_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            s = Settings()
            s.apply(s.validated({"symbol": "AAPL", "profit_bp": 0.5, "fee_rebate_pct": 80}))
            s.save(path)
            self.assertEqual(Settings.load(path).to_dict(), s.to_dict())
            raw = json.load(open(path))
            raw["order_usd"] = "garbage"
            json.dump(raw, open(path, "w"))
            loaded = Settings.load(path)
            self.assertEqual((loaded.order_usd, loaded.symbol, loaded.fee_rebate_pct), (50.0, "AAPL", 80.0))


class SecretsTest(unittest.TestCase):
    FORM = {"hl_account": OWNER.upper().replace("0X", "0x"), "hl_api_key": "0x" + KEY, "lt_account_index": "0",
            "lt_api_key_index": "3", "lt_api_key": "ab" * 40}

    def test_form_is_validated_and_zero_indexes_are_real_values(self):
        s = Secrets().merged(self.FORM)
        self.assertTrue(s.complete)
        self.assertEqual((s.hl_account, s.hl_api_key, s.lt_account_index, s.lt_api_key_index), (OWNER, KEY, 0, 3))
        self.assertFalse(Secrets().merged({"hl_account": OWNER}).complete)
        for bad in ({"hl_account": "0x1234"}, {"hl_api_key": "zz" * 32}, {"hl_api_key": "11" * 31},
                    {"lt_api_key_index": 255}, {"lt_account_index": "x"}, {"lt_api_key": "0x12"}):
            with self.assertRaises(ConfigError):
                Secrets().merged(bad)

    def test_empty_key_fields_keep_what_is_saved(self):
        s = Secrets().merged(self.FORM)
        again = s.merged({"hl_api_key": "", "lt_api_key": "  ", "lt_api_key_index": 4})
        self.assertEqual((again.hl_api_key, again.lt_api_key, again.lt_api_key_index), (KEY, "ab" * 40, 4))

    def test_main_wallet_key_is_refused(self):
        with self.assertRaises(ConfigError) as caught:
            Secrets().merged({"hl_account": AGENT, "hl_api_key": KEY})
        self.assertIn("主钱包", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))

    def test_public_view_never_contains_a_key(self):
        s = Secrets().merged(self.FORM)
        text = json.dumps(s.public())
        self.assertNotIn(KEY, text)
        self.assertNotIn("ab" * 40, text)
        self.assertEqual(s.public()["hl_api_wallet"], AGENT)          # 地址是公开信息，方便核对填没填错
        self.assertTrue(s.public()["hl_key_set"] and s.public()["lt_key_set"])
        self.assertEqual(redact(f"boom {KEY} / {('ab' * 40).upper()}", s), "boom *** / ***")

    def test_file_is_private_and_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "secrets.json")
            s = Secrets().merged(self.FORM)
            s.save(path)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(Secrets.load(path), s)
            self.assertEqual(Secrets.load(os.path.join(tmp, "missing.json")), Secrets())


if __name__ == "__main__":
    unittest.main()
