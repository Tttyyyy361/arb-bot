"""把设置、凭据、两家的连接和引擎串起来，给网页面板调用。

凭据只在这里和下单层之间传递：存在 data/secrets.json（0600），不进日志、不进状态接口、不回显给浏览器。
"""
from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from . import __version__
from . import markets as M
from .brokers import HL, LT, Broker, BrokerError, PaperBroker
from .config import NUMBERS, ConfigError, Secrets, Settings, redact
from .engine import DRAINING, HALTED, RUNNING, STOPPED, Engine, beijing
from .store import Store

log = logging.getLogger("hedgebot.app")

PAPER_LATENCY_HL_MS = 750.0     # 纸面：模拟 Entropy 下单到确认的延迟（实盘 466 次中位 742ms）
PAPER_LATENCY_LT_MS = 320.0     # 纸面：模拟 Lighter 下单到确认的延迟（标准账户固定延迟 300ms，实盘中位 319ms）


class App:
    def __init__(self, data_dir: str, signer_lib: str):
        self.store = Store(data_dir)
        self.signer_lib = signer_lib
        self.settings_path = self.store.path("settings.json")
        self.secrets_path = self.store.path("secrets.json")
        self.settings = Settings.load(self.settings_path)
        self.secrets = Secrets.load(self.secrets_path)
        self.pairs: Dict[str, M.Pair] = {}
        self.skipped: Dict[str, str] = {}
        self.engine: Optional[Engine] = None
        self.boot_error = "正在读取两家的市场列表…"
        self.live_ok = False
        self.live_error = ""
        self.probe: Dict[str, Any] = {}          # 最近一次验证凭证的结果（纸面模式下给面板看余额用）
        self._hl: Optional[Broker] = None
        self._lt: Optional[Broker] = None
        self._lock = asyncio.Lock()              # 面板上的操作一个一个来
        self._tasks: List[asyncio.Task] = []
        self._engine_task: Optional[asyncio.Task] = None

    # ================================================================ 启动
    async def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._boot()))

    async def _account_taker(self, session: aiohttp.ClientSession) -> Decimal:
        """这个账户在 Hyperliquid 的吃单费率（含档位 / 质押 / 推荐折扣）。没填地址或读不到就按基础档 0.045%。"""
        if not self.secrets.hl_account:
            return M.HL_BASE_TAKER_FEE
        try:
            async with session.post(M.HL_INFO_URL, json={"type": "userFees", "user": self.secrets.hl_account},
                                    timeout=aiohttp.ClientTimeout(total=15)) as resp:
                fees = await resp.json(content_type=None)
            rate = Decimal(str(fees["userCrossRate"]))
            discount = Decimal(str(fees.get("activeReferralDiscount") or "0"))
            if Decimal(0) < rate <= Decimal("0.01") and Decimal(0) <= discount < 1:
                return rate * (1 - discount)
        except Exception as error:  # noqa: BLE001
            log.warning("读不到账户的 Hyperliquid 费率（%s），按基础档 0.045%% 算", type(error).__name__)
        return M.HL_BASE_TAKER_FEE

    async def _load_pairs(self) -> None:
        async with aiohttp.ClientSession() as session:
            base = await self._account_taker(session)
            hl = await M.fetch_hl_markets(session, ["io"], base, Decimal(0))
            lt = await M.fetch_lighter_markets(session)
        report = M.build_pairs(hl, lt, symbols=[], exclude=[], aliases={}, max_identity_diff_pct=1.5)
        self.pairs, self.skipped = report.pairs, report.skipped

    async def _boot(self) -> None:
        while True:
            try:
                await self._load_pairs()
                if self.pairs:
                    break
                self.boot_error = "两家现在没有同名、可交易的合约，60 秒后再看"
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self.boot_error = f"读不到两家的市场列表（{type(error).__name__}），10 秒后重试"
                log.warning("%s", self.boot_error)
                await asyncio.sleep(10)
        if self.settings.symbol not in self.pairs:
            self.settings.symbol = ""
        self.engine = Engine(self.pairs, self.store, self.settings)
        self._engine_task = asyncio.create_task(self.engine.run())
        self._use_paper()
        self.boot_error = ""
        log.info("两家同名、可交易的合约：%s", ", ".join(self.pairs))
        self._tasks.append(asyncio.create_task(self._oi_loop()))
        self._tasks.append(asyncio.create_task(self._reconnect_loop()))
        if self.settings.mode == "live":
            error = await self._connect_live()
            if error:
                log.error("实盘没连上：%s", error)
        await self._auto_resume()

    async def _auto_resume(self) -> None:
        """进程重启后回到原来的状态（原来在跑就接着跑）。异常停机的不会自己恢复。"""
        engine = self.engine
        if engine is None or engine.state != STOPPED or engine.desired not in (RUNNING, DRAINING):
            return
        if self.settings.mode == "live" and not (self.live_ok and engine.live):
            return
        async with self._lock:
            message = await engine.start(engine.desired)
        log.info("重启后自动恢复：%s", message)

    def apply_fees(self) -> None:
        """Entropy 手续费按返还比例折算；Lighter 实盘用账户自己的吃单费率（标准账户 = 0）。"""
        keep = Decimal(1) - Decimal(str(self.settings.fee_rebate_pct)) / Decimal(100)
        tick = getattr(self._lt, "taker_fee_tick", None) if self.live_ok else None
        for pair in self.pairs.values():
            pair.fee_hl = (pair.hl.taker_fee or Decimal(0)) * keep
            pair.fee_lt = Decimal(tick) / Decimal(1_000_000) if tick is not None else pair.lt.taker_fee

    def _need_engine(self) -> Engine:
        if self.engine is None:
            raise ConfigError(self.boot_error or "还在启动，等几秒")
        return self.engine

    # ================================================================ 纸面 / 实盘
    def _use_paper(self) -> None:
        engine = self._need_engine()
        hl = PaperBroker(HL, lambda p: engine.hl_feed.book(p.hl.coin), PAPER_LATENCY_HL_MS, lambda p: float(p.fee_hl))
        lt = PaperBroker(LT, lambda p: engine.lt_feed.book(p.lt.market_id), PAPER_LATENCY_LT_MS,
                         lambda p: float(p.fee_lt))
        engine.set_brokers(hl, lt, live=False)
        self.apply_fees()

    async def _open_live(self) -> Tuple[Optional[Broker], Optional[Broker], str]:
        """按已保存的凭证连两家（只读校验，不下单、不改设置）。失败返回原因（已抹掉密钥）。"""
        if not self.secrets.complete:
            return None, None, "凭证还没填全"
        from .hl_broker import HyperliquidBroker
        from .lighter_broker import LighterBroker
        try:
            hl: Broker = HyperliquidBroker(self.secrets.hl_config(), self.pairs, keepalive_sec=20)
            lt: Broker = LighterBroker(self.secrets.lt_config(self.signer_lib), self.pairs, fill_timeout_sec=6,
                                       keepalive_sec=20)
        except Exception as error:  # noqa: BLE001
            return None, None, redact(f"{type(error).__name__}: {error}", self.secrets)[:300]
        results = await asyncio.gather(hl.start(), lt.start(), return_exceptions=True)
        errors = []
        for name, result in (("Entropy", results[0]), ("Lighter", results[1])):
            if isinstance(result, BrokerError):
                errors.append(f"{name}：{redact(result, self.secrets)}")
            elif isinstance(result, BaseException):
                errors.append(f"{name}：{type(result).__name__}（{redact(result, self.secrets)[:160]}）")
        if errors:
            await asyncio.gather(hl.stop(), lt.stop(), return_exceptions=True)
            return None, None, "；".join(errors)[:700]
        return hl, lt, ""

    async def _close_live(self) -> None:
        brokers = [b for b in (self._hl, self._lt) if b is not None]
        self._hl = self._lt = None
        if brokers:
            await asyncio.gather(*(b.stop() for b in brokers), return_exceptions=True)

    async def _connect_live(self) -> str:
        engine = self._need_engine()
        hl, lt, error = await self._open_live()
        if error or hl is None or lt is None:
            self.live_ok, self.live_error = False, error or "连接失败"
            if engine.live:
                engine.connected = False
            return self.live_error
        await self._close_live()
        self._hl, self._lt = hl, lt
        self.live_ok, self.live_error = True, ""
        engine.set_brokers(hl, lt, live=True)
        self.apply_fees()
        try:
            await engine.refresh_account()
        except Exception as error:  # noqa: BLE001
            log.warning("连上了，但读余额 / 持仓没成功：%s", type(error).__name__)
        return ""

    async def set_mode(self, mode: str) -> str:
        engine = self._need_engine()
        if mode not in ("paper", "live"):
            raise ConfigError("模式只能是纸面或实盘")
        async with self._lock:
            if engine.busy or engine.state != STOPPED:
                raise ConfigError("先停止（异常停机的先处理并重新核对），再切换纸面 / 实盘")
            if engine.lots:
                raise ConfigError(f"手里还有 {len(engine.lots)} 单没平，先平掉再切换")
            if mode == "live":
                error = await self._connect_live()
                if error:
                    if self.settings.mode != "live":
                        self._use_paper()
                    raise ConfigError("没切到实盘：" + error)
                self.settings.mode = "live"
                self.settings.save(self.settings_path)
                return "已切到实盘。下面看得到两家的余额和真实持仓；点「启动」才会开始下单。"
            await self._close_live()
            self.live_ok, self.live_error = False, ""
            self._use_paper()
            self.settings.mode = "paper"
            self.settings.save(self.settings_path)
            return "已切到纸面：连真实行情、按真实盘口模拟成交，不下真单。"

    async def save_credentials(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        engine = self._need_engine()
        async with self._lock:
            if engine.live and (engine.lots or engine.state != STOPPED or engine.busy):
                raise ConfigError("实盘正在跑或手里有仓位：先停止并平掉，再换凭证")
            self.secrets = self.secrets.merged(raw)
            self.secrets.save(self.secrets_path)
            if not self.secrets.complete:
                self.probe = {}
                return {"ok": False, "message": "已保存。还没填全，填全后再点一次才会验证。"}
            if self.settings.mode == "live":
                error = await self._connect_live()
                if error:
                    return {"ok": False, "message": "已保存，但验证没通过：" + error}
                return {"ok": True, "message": "已保存，验证通过，实盘已连上。"}
            hl, lt, error = await self._open_live()
            if error or hl is None or lt is None:
                self.probe = {"at": beijing(time.time()), "ok": False, "error": error}
                return {"ok": False, "message": "已保存，但验证没通过：" + error}
            try:
                hl_balance, lt_balance, hl_pos, lt_pos = await asyncio.gather(
                    hl.balance(), lt.balance(), hl.positions(), lt.positions())
                held = sorted(set(hl_pos) | set(lt_pos))
                self.probe = {
                    "at": beijing(time.time()), "ok": True, "entropy": Engine._norm_balance(HL, hl_balance),
                    "lighter": Engine._norm_balance(LT, lt_balance),
                    "positions": "；".join(f"{s}：{Engine._describe(HL, hl_pos.get(s))}，{Engine._describe(LT, lt_pos.get(s))}"
                                          for s in held) or "两家在这些币上都没有持仓"}
            except Exception as error:  # noqa: BLE001
                self.probe = {"at": beijing(time.time()), "ok": True,
                              "error": f"凭证通过了，但读余额没成功（{type(error).__name__}）"}
            finally:
                await asyncio.gather(hl.stop(), lt.stop(), return_exceptions=True)
            return {"ok": True, "message": "已保存，验证通过。现在是纸面模式；要下真单点「实盘」。"}

    async def _lighter_public(self, endpoint: str, params: Dict[str, str]) -> Any:
        """Lighter 的公开只读接口（不带任何凭据）。"""
        spend = getattr(self._lt, "_spend", None)
        if spend is not None:
            spend()
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{M.LIGHTER_BASE_URL}/api/v1/{endpoint}", params=params,
                                   timeout=aiohttp.ClientTimeout(total=15)) as resp:
                return await resp.json(content_type=None)

    async def lighter_accounts(self, address: str) -> Dict[str, Any]:
        """按钱包地址查 Lighter（Robinhood Chain）上的账户序号。公开接口，只发地址，不碰私钥。"""
        address = str(address or "").strip()
        if not (address.startswith("0x") and len(address) == 42 and all(c in "0123456789abcdefABCDEF" for c in address[2:])):
            raise ConfigError("钱包地址要是 0x 开头的 42 位地址")
        try:
            data = await self._lighter_public("accountsByL1Address", {"l1_address": address})
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            raise ConfigError(f"没查到：连 Lighter 出错（{type(error).__name__}），稍后再试")
        rows = data.get("sub_accounts") if isinstance(data, dict) else None
        accounts = []
        for row in rows or []:
            try:
                accounts.append({"index": int(row["index"]), "main": int(row.get("account_type", 0)) == 0})
            except (KeyError, TypeError, ValueError):
                continue
        if not accounts:
            return {"accounts": [], "message": "这个地址在 Lighter（Robinhood Chain）上没有账户。先到 robinhoodchain.lighter.xyz "
                                               "用这个钱包存一笔钱开户；主网（app.lighter.xyz）的账户不通用。"}
        accounts.sort(key=lambda a: (not a["main"], a["index"]))
        text = "、".join(f"{a['index']}（{'主账户' if a['main'] else '子账户'}）" for a in accounts)
        return {"accounts": accounts, "message": f"查到了：账户序号 {text}。已经帮你填上第一个。"}

    async def update_settings(self, raw: Dict[str, Any]) -> str:
        engine = self._need_engine()
        raw = dict(raw or {})
        raw.pop("mode", None)                    # 模式只能走 set_mode
        async with self._lock:
            changes = self.settings.validated(raw)
            symbol = changes.pop("symbol", None)
            if symbol is not None and symbol != self.settings.symbol:
                error = engine.set_symbol(symbol)
                if error:
                    raise ConfigError(error)
            self.settings.apply(changes)
            self.apply_fees()
            self.settings.save(self.settings_path)
        return "参数已保存" + ("（运行中，立即生效）" if engine.state in (RUNNING, DRAINING) else "")

    async def action(self, name: str) -> str:
        engine = self._need_engine()
        live_missing = self.settings.mode == "live" and not (self.live_ok and engine.live)
        async with self._lock:
            if name == "start":
                if live_missing:
                    return "实盘没连上：" + (self.live_error or "先保存并验证凭证")
                return await engine.start()
            if name == "stop":
                return engine.stop_trading()
            if name == "drain":
                return await engine.drain()
            if name == "flatten":
                return engine.flatten()
            if name == "recheck":
                if live_missing:
                    return "实盘没连上，读不了两家的持仓：" + (self.live_error or "")
                return await engine.recheck()
            if name == "reconnect":
                if self.settings.mode != "live":
                    return "现在是纸面模式"
                if engine.busy or engine.state not in (STOPPED, HALTED):
                    return "先停止再重连"
                error = await self._connect_live()
                return "实盘已连上" if not error else "没连上：" + error
            if name == "refresh":
                await engine.refresh_account()
                return "已刷新余额和持仓"
        raise ConfigError("不认识的操作")

    # ================================================================ 后台
    async def _oi_loop(self) -> None:
        """两家现在收不收这个合约的单（公开接口）。会被拒的单不发：一条腿被拒、另一条成交就是单腿。

        Entropy：哪些合约的总持仓量到上限了（到上限不收新开仓单），每 30 秒读一次。
        Lighter：合约是不是停了 / 只允许减仓 / 持仓量快到上限，每 2 分钟读一次（Lighter 限频紧，读得少）。
        """
        rounds = 0
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    async with session.post(M.HL_INFO_URL, json={"type": "perpsAtOpenInterestCap", "dex": "io"},
                                            timeout=aiohttp.ClientTimeout(total=10)) as resp:
                        data = await resp.json(content_type=None) if resp.status == 200 else None
                    if isinstance(data, list) and self.engine is not None:
                        self.engine.oi_capped = {str(item) for item in data}
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                if rounds % 4 == 0:
                    await self._lighter_status(session)
                rounds += 1
                await asyncio.sleep(30)

    async def _lighter_status(self, session: aiohttp.ClientSession) -> None:
        engine = self.engine
        if engine is None:
            return
        spend = getattr(self._lt, "_spend", None)
        if spend is not None:              # 实盘：这个请求和下单走同一个 IP，记进限频额度
            if (self._lt.headroom() or 0) < 25:
                return
            spend()
        try:
            async with session.get(f"{M.LIGHTER_BASE_URL}/api/v1/orderBookDetails",
                                   timeout=aiohttp.ClientTimeout(total=15)) as resp:
                data = await resp.json(content_type=None) if resp.status == 200 else None
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            return
        if isinstance(data, dict) and data.get("order_book_details"):
            engine.lt_no_trade, engine.lt_no_open = M.lighter_market_blocks(data, self.pairs)

    async def _reconnect_loop(self) -> None:
        """实盘模式但没连上（启动时网络不通之类）：每分钟再试一次，连上后回到原来的状态。"""
        while True:
            await asyncio.sleep(60)
            engine = self.engine
            if engine is None or self.settings.mode != "live" or self.live_ok or not self.secrets.complete:
                continue
            if engine.busy or engine.state not in (STOPPED, HALTED) or self._lock.locked():
                continue
            async with self._lock:
                error = await self._connect_live()
            if not error:
                log.info("实盘重新连上了")
                await self._auto_resume()

    async def shutdown(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.engine is not None:
            await self.engine.shutdown()
        if self._engine_task is not None:
            self._engine_task.cancel()
            await asyncio.gather(self._engine_task, return_exceptions=True)
        await self._close_live()
        self.store.close()

    # ================================================================ 给面板
    def status(self) -> Dict[str, Any]:
        engine = self.engine
        return {
            "version": __version__, "now": beijing(time.time()), "boot_error": self.boot_error,
            "mode": self.settings.mode, "live_ok": self.live_ok, "live_error": self.live_error,
            "settings": self.settings.to_dict(), "secrets": self.secrets.public(), "probe": self.probe,
            "symbols": list(self.pairs), "skipped": self.skipped,
            "limits": {key: [spec[2], spec[3]] for key, spec in NUMBERS.items()},
            "engine": engine.status() if engine is not None else None,
        }
