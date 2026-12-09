"""Entropy 实盘下单 = Hyperliquid `/exchange`（Entropy 是 Hyperliquid 的 HIP-3 子交易所 `io`，下单接口、签名完全相同）。

- 读（`/info`）是公开的、按地址查：用**交易账户地址**（存着钱的主钱包地址），不是 API 钱包的地址。
- 写（`/exchange`）用 **API 钱包私钥**签名（app.hyperliquid.xyz/API 生成并授权；它只能下单，不能提币）。
- 每张单都是带限价的 IOC，带随机 cloid。回包里直接有结局：
    {"filled":{"totalSz","avgPx","oid"}}  成交（totalSz 小于下单量 = 只成交了一部分，其余被撤）
    {"error":"Order could not immediately match…"}  一点没成交
    {"error":其它}  被拒
- 结果不明（超时 / 5xx）时不重发：只读地查 `userFillsByTime` 里有没有这个 cloid 的成交，查到就按实际成交算，
  查不到保持「结果不明」交给上层锁住这个合约。
- 实际手续费取 `userFillsByTime` 的 `fee`（不是按费率估的）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from . import hl_sign
from .brokers import (FILLED, HL, PARTIAL, REJECTED, UNFILLED, UNKNOWN, Broker, BrokerError, LegResult,
                      VenuePosition)
from .config import HyperliquidConfig
from .markets import HL_EXCHANGE_URL, HL_INFO_URL, Pair, fmt_decimal, hl_price, hl_size

log = logging.getLogger("hedgebot.hl")

NO_MATCH = "could not immediately match"


def _clean(text: Any, limit: int = 240) -> str:
    return "".join(ch for ch in str(text) if ch.isprintable())[:limit]


def classify_order_reply(status: int, body: Optional[str]) -> Tuple[str, Any]:
    """('accepted', 应答 JSON) | ('refused', 原因) | ('unknown', 原因)。口径同上游 classify_order_reply。"""
    if 200 <= status <= 299:
        try:
            reply = json.loads(body) if body else None
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            return "unknown", f"HTTP {status}，应答读不懂；这张单可能已经下了"
        if reply.get("status") == "ok":
            return "accepted", reply
        if reply.get("status") == "err":
            return "refused", f"交易所在处理前拒绝：{_clean(reply.get('response'))}"
        return "unknown", f"HTTP {status}，应答不认识；这张单可能已经下了"
    if status == 429:
        return "refused", "HTTP 429 限频（处理前被拒，没有下单）"
    if status == 408 or 500 <= status <= 599:
        return "unknown", f"HTTP {status}；结果不明，这张单可能已经下了"
    if 400 <= status <= 499:
        return "refused", f"HTTP {status}：请求在处理前被拒，没有下单（{_clean(body, 120)}）"
    return "unknown", f"HTTP {status} 意料之外；这张单可能已经下了"


def parse_order_status(reply: Dict[str, Any], req_qty: Decimal) -> Tuple[str, Decimal, Optional[float], str, str]:
    """受理后的回包 -> (结局, 成交量, 成交均价, 交易所单号, 说明)。"""
    response = reply.get("response") or {}
    statuses = ((response.get("data") or {}).get("statuses")) if isinstance(response, dict) else None
    if not isinstance(response, dict) or response.get("type") != "order" or not isinstance(statuses, list) \
            or len(statuses) != 1:
        return UNKNOWN, Decimal(0), None, "", "下单回包的形状不认识"
    status = statuses[0]
    if isinstance(status, dict) and "error" in status:
        reason = _clean(status["error"])
        if NO_MATCH in reason.lower():
            return UNFILLED, Decimal(0), None, "", "限价内没有对手盘"
        return REJECTED, Decimal(0), None, "", reason
    if isinstance(status, dict) and "filled" in status:
        filled = status["filled"] or {}
        try:
            size = Decimal(str(filled["totalSz"]))
            price = float(filled["avgPx"])
        except (KeyError, ValueError, ArithmeticError):
            return UNKNOWN, Decimal(0), None, str(filled.get("oid") or ""), "成交回包缺数量或均价"
        oid = str(filled.get("oid") or "")
        if size <= 0 or price <= 0:
            return UNKNOWN, Decimal(0), None, oid, "成交回包的数量 / 均价不合法"
        if size >= req_qty:
            return FILLED, size, price, oid, ""
        return PARTIAL, size, price, oid, "只成交了一部分，其余被 IOC 撤掉"
    if isinstance(status, dict) and "resting" in status:
        oid = str((status.get("resting") or {}).get("oid") or "")
        return UNKNOWN, Decimal(0), None, oid, "IOC 单却回了「挂单中」，需要人工核对"
    return UNKNOWN, Decimal(0), None, "", "下单回包的状态不认识"


class HyperliquidBroker(Broker):
    venue = HL
    live = True

    def __init__(self, cfg: HyperliquidConfig, pairs: Dict[str, Pair], *, info_url: str = HL_INFO_URL,
                 exchange_url: str = HL_EXCHANGE_URL, timeout_sec: float = 8.0, keepalive_sec: float = 20.0):
        self.cfg = cfg
        self.pairs = pairs
        self.info_url = info_url
        self.exchange_url = exchange_url
        self.timeout = aiohttp.ClientTimeout(total=timeout_sec)
        self.keepalive_sec = keepalive_sec
        self.account = cfg.account_address.lower()
        self.agent = ""
        self.account_mode = "unknown"
        self.by_coin = {p.hl.coin: s for s, p in pairs.items()}
        self.dexes = sorted({p.hl.dex for p in pairs.values()})
        self._session: Optional[aiohttp.ClientSession] = None
        self._order_session: Optional[aiohttp.ClientSession] = None     # 下单专用，一直保持热着，和查询分开
        self._nonce = 0
        self._prepared: Dict[str, Tuple[int, bool]] = {}
        self._keepalive: Optional[asyncio.Task] = None
        self.stats = {"orders": 0, "unknown": 0, "last_error": ""}

    # ---------------------------------------------------------------- 连接
    async def start(self) -> None:
        if not self.cfg.complete:
            raise BrokerError("hyperliquid.account_address / api_private_key 没填")
        try:
            self.agent = hl_sign.address_of(self.cfg.api_private_key)
        except ValueError as error:
            raise BrokerError(f"hyperliquid.api_private_key 不是合法私钥：{error}")
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=8, keepalive_timeout=75),
            headers={"Content-Type": "application/json"})
        self._order_session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=2, keepalive_timeout=75),
            headers={"Content-Type": "application/json"})
        owner_role = await self._info({"type": "userRole", "user": self.account})
        owner_kind = owner_role.get("role") if isinstance(owner_role, dict) else None
        if owner_kind in ("subAccount", "vault", "agent"):
            raise BrokerError(
                f"hyperliquid.account_address（{self.account}）是 {owner_kind}，本脚本只支持主账户："
                "填存着钱的主钱包地址（子账户 / 金库下单要带 vaultAddress，这里没做）")
        if self.agent != self.account:
            role = await self._info({"type": "userRole", "user": self.agent})
            kind = role.get("role") if isinstance(role, dict) else None
            owner = ((role.get("data") or {}).get("user") or "").lower() if isinstance(role, dict) else ""
            if kind == "agent" and owner == self.account:
                pass
            elif kind == "agent":
                raise BrokerError(f"这把 API 钱包（{self.agent}）授权给的是 {owner}，不是配置里的 account_address {self.account}")
            elif kind == "missing":
                raise BrokerError(
                    f"这把 API 钱包（{self.agent}）在 Hyperliquid 上没有被任何账户授权。"
                    "到 app.hyperliquid.xyz/API 用 Entropy 那个钱包生成并授权（Authorize），再把私钥填进来。")
            else:
                raise BrokerError(f"api_private_key 对应的地址 {self.agent} 是 {kind}，不是 API 钱包；"
                                  "account_address 填主钱包地址，api_private_key 填 API 钱包私钥")
        else:
            raise BrokerError("填的是主钱包自己的私钥，这里不收（它能提币）。请到 app.hyperliquid.xyz/API "
                              "生成并授权一个 API 钱包，填 API 钱包的私钥")
        mode = await self._info({"type": "userAbstraction", "user": self.account})
        self.account_mode = mode if isinstance(mode, str) else "unknown"
        await self._warm()
        if self.keepalive_sec > 0:
            self._keepalive = asyncio.create_task(self._keep_warm())

    async def stop(self) -> None:
        if self._keepalive:
            self._keepalive.cancel()
        for session in (self._session, self._order_session):
            if session:
                await session.close()
        self._session = self._order_session = None

    async def _ping(self) -> None:
        assert self._order_session is not None
        async with self._order_session.post(self.info_url, json={"type": "exchangeStatus"},
                                            timeout=self.timeout) as resp:
            await resp.read()

    async def _warm(self) -> None:
        """让下单专用的两条连接都热着（两个请求同时发，各占一条）：信号来了不用握手。`exchangeStatus` 权重 2。"""
        await asyncio.gather(self._ping(), self._ping(), return_exceptions=True)

    async def _keep_warm(self) -> None:
        while True:
            await asyncio.sleep(self.keepalive_sec)
            try:
                await self._warm()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                log.debug("Hyperliquid 保活失败：%s", error)

    async def _info(self, body: Dict[str, Any]) -> Any:
        assert self._session is not None
        async with self._session.post(self.info_url, json=body, timeout=self.timeout) as resp:
            if resp.status != 200:
                raise BrokerError(f"Hyperliquid info {body.get('type')} HTTP {resp.status}")
            return await resp.json(content_type=None)

    def _next_nonce(self) -> int:
        now = int(time.time() * 1000)
        self._nonce = now if now > self._nonce else self._nonce + 1
        return self._nonce

    async def _exchange(self, action: Dict[str, Any]) -> Tuple[int, Optional[str], float]:
        """签名并发出。返回 (HTTP 状态, 正文, 写出请求前花的毫秒)。传输层异常原样抛出。"""
        assert self._order_session is not None
        started = time.perf_counter()
        nonce = self._next_nonce()
        signature = hl_sign.sign_l1_action(self.cfg.api_private_key, action, nonce)
        payload = json.dumps({"action": action, "nonce": nonce, "signature": signature, "vaultAddress": None},
                             separators=(",", ":"))
        send_ms = (time.perf_counter() - started) * 1000
        async with self._order_session.post(self.exchange_url, data=payload, timeout=self.timeout) as resp:
            try:
                text = await resp.text()
            except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeDecodeError):
                text = None
            return resp.status, text, send_ms

    # ---------------------------------------------------------------- 下单
    async def place_ioc(self, pair: Pair, is_buy: bool, qty: Decimal, limit_px: Decimal,
                        reduce_only: bool) -> LegResult:
        started = time.perf_counter()
        result = LegResult(venue=HL, status=REJECTED, is_buy=is_buy, req_qty=qty, limit_px=limit_px,
                           reduce_only=reduce_only, sent_wall_ms=int(time.time() * 1000))
        try:
            size = hl_size(qty, pair.hl.sz_decimals)
            if size <= 0 or (reduce_only and size != qty):
                raise ValueError("数量按 szDecimals 取整后为 0，或只减仓数量有零头")
            price = hl_price(limit_px, pair.hl.sz_decimals, is_buy)
        except (ValueError, ArithmeticError) as error:
            result.detail = f"没有发单：{error}"
            return result
        result.req_qty = size
        result.limit_px = price
        cloid = "0x" + secrets.token_hex(16)
        result.order_id = cloid
        action = hl_sign.order_action(pair.hl.asset_id, is_buy, fmt_decimal(price), fmt_decimal(size),
                                      reduce_only, cloid)
        self.stats["orders"] += 1
        try:
            status, body, send_ms = await self._exchange(action)
            result.send_ms = send_ms
        except aiohttp.ClientConnectorError as error:
            result.detail = f"连不上 Hyperliquid，没有发单：{_clean(error, 120)}"
            result.done_ms = (time.perf_counter() - started) * 1000
            return result
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            result.status = UNKNOWN
            result.detail = f"请求发出后出错（{type(error).__name__}），结果不明"
            await self._resolve_unknown(result)
            result.done_ms = (time.perf_counter() - started) * 1000
            return result
        kind, value = classify_order_reply(status, body)
        if kind == "refused":
            result.detail = str(value)
        elif kind == "unknown":
            result.status = UNKNOWN
            result.detail = str(value)
            await self._resolve_unknown(result)
        else:
            outcome, filled, avg, oid, note = parse_order_status(value, size)
            result.status, result.filled_qty, result.avg_px, result.detail = outcome, filled, avg, note
            if oid:
                result.order_id = oid
            if outcome == UNKNOWN:
                await self._resolve_unknown(result, cloid=cloid)
        if result.status == UNKNOWN:
            self.stats["unknown"] += 1
        if result.status in (REJECTED, UNKNOWN):
            self.stats["last_error"] = result.detail
        result.done_ms = (time.perf_counter() - started) * 1000
        return result

    async def _fills_since(self, start_ms: int) -> List[Dict[str, Any]]:
        data = await self._info({"type": "userFillsByTime", "user": self.account, "startTime": int(start_ms),
                                 "aggregateByTime": False})
        return data if isinstance(data, list) else []

    async def _resolve_unknown(self, result: LegResult, cloid: Optional[str] = None) -> None:
        """结果不明：只读地找这张单的成交（按 cloid）。找到就按实际成交改结局；找不到保持不明。"""
        cloid = cloid or (result.order_id if result.order_id.startswith("0x") else None)
        if not cloid:
            return
        for attempt in range(4):
            await asyncio.sleep(1.0 + 0.5 * attempt)
            try:
                fills = await self._fills_since(result.sent_wall_ms - 5_000)
            except (aiohttp.ClientError, asyncio.TimeoutError, BrokerError):
                continue
            mine = [f for f in fills if str(f.get("cloid") or "").lower() == cloid.lower()]
            if not mine:
                continue
            try:
                size = sum(Decimal(str(f["sz"])) for f in mine)
                value = sum(Decimal(str(f["sz"])) * Decimal(str(f["px"])) for f in mine)
                fee = sum(float(f.get("fee") or 0) for f in mine if f.get("feeToken") in (None, "USDC"))
            except (KeyError, ValueError, ArithmeticError):
                return
            if size <= 0:
                return
            result.filled_qty = size
            result.avg_px = float(value / size)
            result.order_id = str(mine[0].get("oid") or result.order_id)
            result.status = FILLED if size >= result.req_qty else PARTIAL
            result.detail = f"下单应答不明，按成交记录核实：成交 {size}"
            return
        result.detail += "；之后 6 秒内的成交记录里没有这张单（多半没成交，但不能确定）"

    async def actual_fees(self, legs: List[LegResult]) -> None:
        mine = [l for l in legs if l.venue == HL and l.filled_qty > 0 and l.fee_usd is None and l.order_id]
        if not mine:
            return
        start = min(l.sent_wall_ms for l in mine) - 5_000
        for attempt in range(3):
            try:
                fills = await self._fills_since(start)
            except (aiohttp.ClientError, asyncio.TimeoutError, BrokerError):
                fills = []
            for leg in mine:
                if leg.fee_usd is not None:
                    continue
                rows = [f for f in fills if str(f.get("oid")) == leg.order_id
                        or str(f.get("cloid") or "").lower() == leg.order_id.lower()]
                if not rows or any(f.get("feeToken") not in (None, "USDC") for f in rows):
                    continue
                try:
                    size = sum(Decimal(str(f["sz"])) for f in rows)
                    fee = sum(float(f.get("fee") or 0) for f in rows)
                except (KeyError, ValueError, ArithmeticError):
                    continue
                if size >= leg.filled_qty:      # 成交明细到齐了才算数
                    leg.fee_usd = fee
            if all(l.fee_usd is not None for l in mine):
                return
            await asyncio.sleep(1.0 + attempt)

    # ---------------------------------------------------------------- 杠杆 / 保证金模式
    def _wants_cross(self, pair: Pair) -> bool:
        return self.cfg.margin_mode == "cross" and not pair.hl.only_isolated

    async def prepare(self, pair: Pair, leverage: int) -> None:
        want_lev = max(1, min(int(leverage), pair.hl.max_leverage))
        want_cross = self._wants_cross(pair)
        if self._prepared.get(pair.symbol) == (want_lev, want_cross):
            return
        query = {"type": "activeAssetData", "user": self.account, "coin": pair.hl.coin}

        def matches(data: Any) -> bool:
            lev = (data or {}).get("leverage") if isinstance(data, dict) else None
            return isinstance(lev, dict) and lev.get("value") == want_lev and \
                (lev.get("type") == "cross") == want_cross

        try:
            if matches(await self._info(query)):
                self._prepared[pair.symbol] = (want_lev, want_cross)
                return
            status, body, _ = await self._exchange(
                hl_sign.update_leverage_action(pair.hl.asset_id, want_cross, want_lev))
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise BrokerError(f"Entropy {pair.symbol} 设杠杆时网络出错：{type(error).__name__}")
        kind, value = classify_order_reply(status, body)
        if kind != "accepted":
            raise BrokerError(f"Entropy {pair.symbol} 设 {want_lev}x {'全仓' if want_cross else '逐仓'}被拒：{value}")
        for _ in range(5):
            await asyncio.sleep(0.2)
            try:
                if matches(await self._info(query)):
                    self._prepared[pair.symbol] = (want_lev, want_cross)
                    return
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue
        raise BrokerError(f"Entropy {pair.symbol} 的杠杆 / 保证金模式读回没确认，这次不下单")

    # ---------------------------------------------------------------- 账户
    async def positions(self) -> Dict[str, VenuePosition]:
        out: Dict[str, VenuePosition] = {}
        for dex in self.dexes:
            state = await self._info({"type": "clearinghouseState", "user": self.account, "dex": dex})
            for row in (state or {}).get("assetPositions") or []:
                pos = row.get("position") or {}
                symbol = self.by_coin.get(pos.get("coin"))
                if symbol is None:
                    continue
                qty = Decimal(str(pos.get("szi") or "0"))
                if qty == 0:
                    continue
                out[symbol] = VenuePosition(qty=qty, entry_px=float(pos.get("entryPx") or 0),
                                            info={"leverage": pos.get("leverage"),
                                                  "liquidation_px": pos.get("liquidationPx"),
                                                  "margin_used": pos.get("marginUsed")})
        return out

    async def balance(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"account": self.account, "api_wallet": self.agent, "account_mode": self.account_mode}
        if self.account_mode in ("unifiedAccount", "portfolioMargin"):
            spot = await self._info({"type": "spotClearinghouseState", "user": self.account})
            usdc = next((b for b in (spot or {}).get("balances") or [] if b.get("coin") == "USDC"), None)
            total = float((usdc or {}).get("total") or 0)
            out["usdc_total"] = total
            out["usdc_available"] = total - float((usdc or {}).get("hold") or 0)
            out["note"] = "统一账户：余额在现货账户里，各 dex 共用"
            return out
        for dex in self.dexes:
            state = await self._info({"type": "clearinghouseState", "user": self.account, "dex": dex})
            summary = (state or {}).get("marginSummary") or {}
            out[f"dex_{dex or 'main'}"] = {"account_value": float(summary.get("accountValue") or 0),
                                           "withdrawable": float((state or {}).get("withdrawable") or 0),
                                           "margin_used": float(summary.get("totalMarginUsed") or 0)}
        out["note"] = "标准账户：每个 dex 的保证金是分开的，钱要在 Entropy（io）这个 dex 里"
        return out

    async def taker_rate(self) -> Optional[Decimal]:
        """账户在主 dex 的吃单费率（含交易量档位与质押折扣、扣掉推荐折扣）。读不到返回 None。"""
        try:
            fees = await self._info({"type": "userFees", "user": self.account})
            rate = Decimal(str(fees["userCrossRate"]))
            discount = Decimal(str(fees.get("activeReferralDiscount") or "0"))
            if rate <= 0 or rate > Decimal("0.01") or not (0 <= discount < 1):
                return None
            return rate * (1 - discount)
        except (aiohttp.ClientError, asyncio.TimeoutError, BrokerError, KeyError, ValueError, ArithmeticError):
            return None

    def health(self) -> Dict[str, Any]:
        return {"mode": "live", "account": self.account, "api_wallet": self.agent,
                "account_mode": self.account_mode, **self.stats}
