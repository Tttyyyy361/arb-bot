"""Hyperliquid 签名：官方向量。签错了下单只会被拒，但被拒之前谁也看不出来，所以这里钉死。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # 不经过 helpers：这个文件只依赖签名模块

from hedgebot import hl_sign  # noqa: E402


class HlSignTest(unittest.TestCase):
    KEY = "e908f86dbb4d55ac876378565aafeabc187f6690f046459397b17d9b9a19688e"

    def test_matches_official_rust_sdk_published_vector(self):
        # 官方 Rust SDK（hyperliquid-rust-sdk/src/signature）公布的向量：给定 connectionId 的主网签名。
        connection = bytes.fromhex("de6c4037798a4434ca03cd05f00e3b803126221375cd1e7eaaaf041768be06eb")
        sig = hl_sign.sign_digest(self.KEY, hl_sign.signing_digest(connection, mainnet=True))
        self.assertEqual(sig["r"], "0xfa8a41f6a3fa728206df80801a83bcbfbab08649cd34d9c0bfba7c7b2f99340f")
        self.assertEqual(sig["s"], "0x53a00226604567b98a1492803190d65a201d6805e5831b7044f17fd530aec784")
        self.assertEqual(sig["v"], 28)

    def test_action_hash_matches_official_python_algorithm(self):
        # 官方 Python SDK 的 action_hash（msgpack + nonce + vault 标记）对同一张单算出的值。
        action = hl_sign.order_action(0, True, "1234.5", "0.001", False, "0x000102030405060708090a0b0c0d0e0f")
        self.assertEqual(hl_sign.action_hash(action, 1_750_000_000_000).hex(),
                         "5c7089a522613674f7c2a73bab7db1e071ec64495fd976a39880bdd635049ab4")

    def test_field_order_is_part_of_the_signature(self):
        action = hl_sign.order_action(200014, False, "129.05", "0.388", True, "0x" + "ab" * 16)
        self.assertEqual(list(action), ["type", "orders", "grouping"])
        self.assertEqual(list(action["orders"][0]), ["a", "b", "p", "s", "r", "t", "c"])
        self.assertEqual(action["orders"][0]["t"], {"limit": {"tif": "Ioc"}})
        self.assertEqual(list(hl_sign.update_leverage_action(200014, False, 3)),
                         ["type", "asset", "isCross", "leverage"])

    def test_nonce_and_testnet_change_the_signature(self):
        action = hl_sign.order_action(1, True, "10", "1", False)
        a = hl_sign.sign_l1_action(self.KEY, action, 1)
        self.assertNotEqual(a, hl_sign.sign_l1_action(self.KEY, action, 2))
        self.assertNotEqual(a, hl_sign.sign_l1_action(self.KEY, action, 1, mainnet=False))
        self.assertEqual(a, hl_sign.sign_l1_action("0x" + self.KEY, action, 1))

    def test_address_and_bad_keys(self):
        self.assertEqual(hl_sign.address_of(self.KEY), "0xcd49bbac6e85fdeb167eb7ca41a945d2b8758f6f")
        for bad in ("", "0x1234", "zz" * 32):
            with self.assertRaises(ValueError):
                hl_sign.address_of(bad)

    def test_matches_official_python_sdk_when_installed(self):
        try:
            from eth_account import Account
            from hyperliquid.utils.signing import sign_l1_action
        except ImportError:
            self.skipTest("没装官方 hyperliquid-python-sdk（可选）")
        wallet = Account.from_key(self.KEY)
        action = hl_sign.order_action(200014, True, "129.05", "0.388", False, "0x" + "0f" * 16)
        official = sign_l1_action(wallet, action, None, 1_796_813_832_778, None, True)
        mine = hl_sign.sign_l1_action(self.KEY, action, 1_796_813_832_778)
        self.assertEqual((int(official["r"], 16), int(official["s"], 16), official["v"]),
                         (int(mine["r"], 16), int(mine["s"], 16), mine["v"]))


if __name__ == "__main__":
    unittest.main()
