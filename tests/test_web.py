"""面板与应用层的测试：不连网。引擎手工搭好（不跑行情），交易所连接用假的顶替。"""
import json
import os
import re
import stat
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from helpers import make_pair

from hedgebot import hl_sign
from hedgebot.app import App
from hedgebot.config import ConfigError
from hedgebot.engine import RUNNING, STOPPED, Engine
from hedgebot.web import COOKIE, PAGE, Auth, WebPanel

PASSWORD = "correct horse 42"
HL_KEY = "11" * 32
LT_KEY = "cd" * 40
OWNER = "0x" + "ab" * 20
CREDS = {"hl_account": OWNER, "hl_api_key": HL_KEY, "lt_account_index": "7", "lt_api_key_index": "3",
         "lt_api_key": LT_KEY}
WRITE = {"X-HB": "1"}


class PanelCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.core = App(self.tmp.name, "/nonexistent/signer.so")
        self.addCleanup(self.core.store.close)
        self.auth = Auth(self.core.store.path("auth.json"))
        self.auth.set_password(PASSWORD)
        self.panel = WebPanel(self.core, self.auth, "127.0.0.1", 0)
        self.client = TestClient(TestServer(self.panel.build()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def boot(self):
        """不连网把引擎搭起来（纸面）。"""
        core = self.core
        core.pairs = {"NVDA": make_pair("NVDA", market_id=15), "AAPL": make_pair("AAPL", market_id=10)}
        core.engine = Engine(core.pairs, core.store, core.settings)
        core.engine.settle_scale = 0.0
        core._use_paper()
        core.boot_error = ""
        return core.engine

    async def login(self):
        resp = await self.client.post("/api/login", json={"password": PASSWORD}, headers=WRITE)
        self.assertEqual(resp.status, 200)
        return resp

    async def post(self, path, body):
        resp = await self.client.post(path, json=body, headers=WRITE)
        return resp.status, await resp.json()


class AuthTest(PanelCase):
    async def test_nothing_is_readable_without_a_session(self):
        for path in ("/api/status", "/api/trades.csv"):
            self.assertEqual((await self.client.get(path)).status, 401)
        for path in ("/api/settings", "/api/credentials", "/api/mode", "/api/action", "/api/password", "/api/logout",
                     "/api/lighter-accounts"):
            status, body = await self.post(path, {})
            self.assertEqual(status, 401, path)
        self.assertEqual((await self.client.get("/api/nope")).status, 401)

    async def test_writes_need_the_panel_header(self):
        resp = await self.client.post("/api/login", json={"password": PASSWORD})     # 没带 X-HB：跨站表单伪造不了这个头
        self.assertEqual(resp.status, 403)
        await self.login()
        resp = await self.client.post("/api/action", json={"name": "stop"})
        self.assertEqual(resp.status, 403)

    async def test_session_cookie_flags(self):
        resp = await self.login()
        cookie = resp.headers["Set-Cookie"]
        self.assertIn(COOKIE + "=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertEqual((await self.client.get("/api/status")).status, 200)
        await self.post("/api/logout", {})
        self.assertEqual((await self.client.get("/api/status")).status, 401)

    async def test_wrong_passwords_lock_the_address_out(self):
        for _ in range(5):
            status, body = await self.post("/api/login", {"password": "nope"})
            self.assertEqual((status, body["error"]), (401, "密码不对"))
        status, body = await self.post("/api/login", {"password": PASSWORD})          # 密码对了也得等
        self.assertEqual(status, 429)
        self.assertIn("秒后再试", body["error"])
        self.assertTrue(0 < self.auth.locked_for("127.0.0.1") <= 30)

    async def test_login_flood_is_capped_for_everyone(self):
        auth = Auth(os.path.join(self.tmp.name, "other.json"))
        self.assertEqual([auth.flooded() for _ in range(12)], [False] * 10 + [True] * 2)

    async def test_changing_the_password_ends_every_session(self):
        await self.login()
        status, body = await self.post("/api/password", {"old": "wrong", "new": "another pass 9"})
        self.assertEqual(status, 400)
        status, body = await self.post("/api/password", {"old": PASSWORD, "new": "short"})
        self.assertEqual((status, body["error"]), (400, "密码至少 8 位"))
        status, body = await self.post("/api/password", {"old": PASSWORD, "new": "another pass 9"})
        self.assertEqual(status, 200)
        self.assertEqual((await self.client.get("/api/status")).status, 401)
        self.assertFalse(self.auth.verify(PASSWORD))
        self.assertTrue(self.auth.verify("another pass 9"))

    async def test_password_reset_from_the_command_line_takes_effect_without_restart(self):
        await self.login()
        other = Auth(self.auth.path)                 # `main.py passwd` 是另一个进程
        os.utime(self.auth.path, (1, 1))
        other.set_password("reset from shell 1")
        self.assertEqual((await self.client.get("/api/status")).status, 401)        # 旧登录作废
        self.assertTrue(self.auth.verify("reset from shell 1"))
        self.assertFalse(self.auth.verify(PASSWORD))

    async def test_password_file_holds_only_a_salted_hash(self):
        text = open(self.auth.path, encoding="utf-8").read()
        self.assertNotIn(PASSWORD, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.auth.path).st_mode), 0o600)
        with self.assertRaises(ConfigError):
            self.auth.set_password("1234567")


class PageTest(PanelCase):
    async def test_page_pulls_nothing_from_other_sites(self):
        resp = await self.client.get("/")
        html = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertEqual(re.findall(r"""(?:src|href)\s*=\s*["']?(?:https?:)?//""", html), [])
        self.assertNotIn("<link", html)
        self.assertNotIn("@import", html)
        self.assertEqual(len(re.findall(r"<script", html)), 1)
        csp = resp.headers["Content-Security-Policy"]
        nonce = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)
        self.assertIn(f'<script nonce="{nonce}">', html)
        self.assertNotIn("unsafe-inline", csp)
        self.assertIn("default-src 'none'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertNotIn("aiohttp", resp.headers.get("Server", ""))
        other = await (await self.client.get("/")).text()
        self.assertNotIn(nonce, other)                # 每次一个新的 nonce

    def test_no_inline_event_handlers(self):
        self.assertEqual(re.findall(r"\son[a-z]+\s*=", PAGE.split("<script")[0]), [])


class FlowTest(PanelCase):
    async def test_status_before_the_market_list_is_loaded(self):
        await self.login()
        body = await (await self.client.get("/api/status")).json()
        self.assertIsNone(body["engine"])
        self.assertTrue(body["boot_error"])
        status, body = await self.post("/api/action", {"name": "start"})
        self.assertEqual(status, 400)

    async def test_settings_are_validated_saved_and_applied(self):
        engine = self.boot()
        await self.login()
        status, body = await self.post("/api/settings", {"symbol": "nvda", "profit_bp": "0.5", "order_usd": "100",
                                                         "max_units": "30", "fee_rebate_pct": "80", "mode": "live"})
        self.assertEqual((status, body["message"]), (200, "参数已保存"))
        s = self.core.settings
        self.assertEqual((s.symbol, s.profit_bp, s.order_usd, s.max_units, s.mode), ("NVDA", 0.5, 100.0, 30, "paper"))
        self.assertIs(engine.s, s)
        saved = json.load(open(self.core.settings_path, encoding="utf-8"))
        self.assertEqual((saved["symbol"], saved["max_units"]), ("NVDA", 30))
        pair = self.core.pairs["NVDA"]
        self.assertAlmostEqual(float(pair.fee_hl), 0.00009 * 0.2)       # 返还 80%：按剩下的 20% 算利润
        self.assertAlmostEqual(pair.fee_round_trip_bp, 0.36)
        for bad, message in (({"order_usd": "5"}, "单笔金额"), ({"symbol": "TSLA"}, "没有这个同名合约"),
                             ({"max_units": "2.5"}, "整数"), ({"profit_bp": "x"}, "数字")):
            status, body = await self.post("/api/settings", bad)
            self.assertEqual(status, 400)
            self.assertIn(message, body["error"])
        self.assertEqual(s.order_usd, 100.0)

    async def test_buttons_drive_the_engine(self):
        engine = self.boot()
        await self.login()
        status, body = await self.post("/api/action", {"name": "start"})
        self.assertIn("先选一个币种", body["message"])
        await self.post("/api/settings", {"symbol": "NVDA"})
        status, body = await self.post("/api/action", {"name": "start"})
        self.assertIn("已启动", body["message"])
        self.assertEqual(engine.state, RUNNING)
        view = await (await self.client.get("/api/status")).json()
        self.assertEqual((view["engine"]["state"], view["engine"]["symbol"], view["mode"]), ("running", "NVDA", "paper"))
        self.assertIn("采集基准样本", view["engine"]["blocked"])
        status, body = await self.post("/api/settings", {"symbol": "AAPL"})
        self.assertEqual((status, body["error"]), (400, "先停止，再换币种"))
        status, body = await self.post("/api/action", {"name": "drain"})
        self.assertIn("没有仓位", body["message"])
        self.assertEqual(engine.state, STOPPED)
        status, body = await self.post("/api/action", {"name": "recheck"})
        self.assertIn("核对通过", body["message"])
        status, body = await self.post("/api/action", {"name": "explode"})
        self.assertEqual(status, 400)
        resp = await self.client.get("/api/trades.csv")
        self.assertEqual(resp.status, 200)

    async def test_lighter_account_lookup_by_wallet_address(self):
        self.boot()
        await self.login()
        asked = []

        async def public(endpoint, params):
            asked.append((endpoint, params))
            return {"code": 200, "sub_accounts": [{"index": 1305, "account_type": 1}, {"index": 1200, "account_type": 0}]}
        self.core._lighter_public = public
        status, body = await self.post("/api/lighter-accounts", {"address": OWNER})
        self.assertEqual(status, 200)
        self.assertEqual(body["accounts"], [{"index": 1200, "main": True}, {"index": 1305, "main": False}])
        self.assertIn("1200（主账户）", body["message"])
        self.assertEqual(asked, [("accountsByL1Address", {"l1_address": OWNER})])        # 只发了地址

        async def nothing(endpoint, params):
            return {"code": 21100, "message": "account not found"}
        self.core._lighter_public = nothing
        status, body = await self.post("/api/lighter-accounts", {"address": OWNER})
        self.assertEqual((status, body["accounts"]), (200, []))
        self.assertIn("没有账户", body["message"])
        status, body = await self.post("/api/lighter-accounts", {"address": "0x123"})
        self.assertEqual(status, 400)

    async def test_live_needs_complete_and_verified_credentials(self):
        self.boot()
        await self.login()
        status, body = await self.post("/api/mode", {"mode": "live"})
        self.assertEqual(status, 400)
        self.assertIn("凭证还没填全", body["error"])
        self.assertEqual(self.core.settings.mode, "paper")
        status, body = await self.post("/api/mode", {"mode": "paper"})
        self.assertEqual(status, 200)


class SecretsTest(PanelCase):
    async def save(self, error="Entropy：这把 API 钱包没有被任何账户授权"):
        self.boot()
        await self.login()

        async def refuse():
            return None, None, error
        self.core._open_live = refuse                 # 不连网：两家都「验证没通过」
        return await self.post("/api/credentials", CREDS)

    async def test_keys_go_in_but_never_come_out(self):
        status, body = await self.save()
        self.assertEqual((status, body["ok"]), (200, False))
        self.assertIn("已保存，但验证没通过", body["message"])
        text = await (await self.client.get("/api/status")).text()
        for secret in (HL_KEY, LT_KEY, HL_KEY.upper(), LT_KEY.upper()):
            self.assertNotIn(secret, text)
        view = json.loads(text)["secrets"]
        self.assertEqual((view["hl_account"], view["hl_key_set"], view["lt_key_set"], view["complete"]),
                         (OWNER, True, True, True))
        self.assertEqual(view["hl_api_wallet"], hl_sign.address_of(HL_KEY))
        self.assertEqual((view["lt_account_index"], view["lt_api_key_index"]), (7, 3))
        self.assertNotIn(HL_KEY, await (await self.client.get("/")).text())

    async def test_secrets_file_is_private(self):
        await self.save()
        path = self.core.secrets_path
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp.name).st_mode), 0o700)
        self.assertEqual(json.load(open(path, encoding="utf-8"))["hl_api_key"], HL_KEY)
        for name in os.listdir(self.tmp.name):       # 别的文件里都没有私钥
            full = os.path.join(self.tmp.name, name)
            if name != "secrets.json" and os.path.isfile(full):
                self.assertNotIn(HL_KEY, open(full, encoding="utf-8", errors="replace").read(), name)

    async def test_error_text_from_an_exchange_is_scrubbed(self):
        status, body = await self.save(error=f"boom key={HL_KEY} other={LT_KEY.upper()}")
        self.assertNotIn(HL_KEY, json.dumps(body))
        self.assertNotIn(LT_KEY.upper(), json.dumps(body))
        self.assertIn("key=***", body["message"])

    async def test_blank_key_fields_keep_the_saved_keys(self):
        await self.save()
        status, body = await self.post("/api/credentials", {"hl_account": OWNER, "hl_api_key": "", "lt_api_key": "",
                                                            "lt_account_index": "8", "lt_api_key_index": "3"})
        self.assertEqual(status, 200)
        self.assertEqual((self.core.secrets.hl_api_key, self.core.secrets.lt_api_key,
                          self.core.secrets.lt_account_index), (HL_KEY, LT_KEY, 8))

    async def test_main_wallet_key_and_garbage_are_refused(self):
        self.boot()
        await self.login()
        status, body = await self.post("/api/credentials", {**CREDS, "hl_account": hl_sign.address_of(HL_KEY)})
        self.assertEqual(status, 400)
        self.assertIn("主钱包", body["error"])
        self.assertNotIn(HL_KEY, json.dumps(body))
        status, body = await self.post("/api/credentials", {**CREDS, "hl_api_key": "not-a-key"})
        self.assertEqual(status, 400)
        self.assertFalse(os.path.exists(self.core.secrets_path))


if __name__ == "__main__":
    unittest.main()
