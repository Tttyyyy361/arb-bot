"""Lighter（Robinhood Chain 部署）实盘下单。

要点（口径来自上游 arb-bot `crates/exec/src/lighter_broker.rs` 与官方文档，接口用公开账户实测过）：
- 签名只用官方签名库（lighter_signer.py）。nonce 是这把 API key 在服务端的顺序号：启动时读 `nextNonce`，
  之后本地 +1；一旦有一笔没被明确接受，下一单先重读。**这把 API key 不要再给别的程序用**。
- `POST /api/v1/sendTx`（表单：tx_type + tx_info）。`code: 200` 只表示 API 收下了，**不是成交**。
  应答分三类：收下（code 200 且 tx_hash 与签名的一致）、明确拒绝（429 / 业务码，nonce 没被用掉）、
  结果不明（5xx / 超时 / 读不懂）。结果不明绝不重发。
- 成交确认两条路：
    快：公开推送 `account_all_trades/{账户}`（不用鉴权），撮合后几十毫秒到，带我们的客户订单号；
        推送里的成交量凑够下单量 = 全部成交。
    准：`GET accountOrders?client_order_indexes=…`（要鉴权），撮合后约 1 秒才查得到，给出终态与累计成交。
        没成交 / 只成交一部分只有这条路能确认。
  标准账户（0 手续费）的吃单在 sendTx 之后约 0.3 秒才撮合（交易所给 0 费率账户的固定延迟）。
- 读账户、读 nonce 是公开接口；读订单、读费率要鉴权 token（签名库生成，10 分钟有效）。
- 限频（官方文档 Rate Limits → Lighter on Robinhood Chain）：标准账户**所有 REST 请求加起来每分钟 60 个**
  （sendTx 也算在里面），另外下单类交易每分钟 40 笔。超了回 429 —— 要是正好是对冲的那条腿被 429，就成单腿了。
  所以这里自己记账：额度不够留给「一张单 + 它的确认」时，`why_not_ready()` 直接说没准备好，上层就不发这一对单。
  行情全走 WebSocket，REST 只在下单 / 确认 / 对账时用。
- 下单走一条专用的、一直保持热着的连接（和查询分开）：信号来了不用等握手，也不会排在某个查询后面。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from decimal import Decimal
from typing import Any, Deque, Dict, List, Optional, Tuple

import aiohttp
import websockets

from .brokers import (FILLED, LT, PARTIAL, REJECTED, UNFILLED, UNKNOWN, Broker, BrokerError, LegResult,
                      VenuePosition)
from .config import LighterConfig
from .lighter_signer import (CHAIN_ID_RH, MARGIN_CROSS, MARGIN_ISOLATED, LighterSigner, SignedTx, SignerError,
                             margin_fraction)
from .markets import LIGHTER_BASE_URL, LIGHTER_WS_URL, Pair, lt_base_amount, lt_price_ticks

log = logging.getLogger("hedgebot.lighter")

# 一点没成交、而且原因是「限价内吃不到」的终态；其它 canceled-* 是交易所规则拒单（保证金、只减仓……）。
NO_LIQUIDITY = {"canceled", "canceled-not-enough-liquidity", "canceled-too-much-slippage", "canceled-expired",
                "canceled-ioc"}
MAX_CLIENT_INDEX = (1 << 48) - 1

# 限频（滚动 60 秒）。标准账户：REST 一共 60 个 / 分钟、下单类交易 40 笔 / 分钟。
# 付费档（plus / premium）读请求按权重算、下单另有几千笔的额度，这里给一个远低于官方上限的保守数。
LIMITS = {"standard": (60, 40)}
LIMITS_PAID = (200, 600)
ORDER_RESERVE = 10        # 发一张单要留的额度：sendTx 1 个 + 最坏情况下查订单终态、重读 nonce、读持仓


def classify_send(status: int, body: Optional[bytes], expected_hash: str) -> Tuple[str, str]:
    """('accepted' | 'refused' | 'unknown', 说明)。规则同上游 classify_send：拿不准一律 unknown。"""
    if status == 429:
        return "refused", "sendTx 被限频（HTTP 429，处理前被拒）"
    if 500 <= status <= 599:
        return "unknown", f"sendTx HTTP {status}：请求发出后服务端出错，结果不明"
    try:
        value = json.loads(body) if body else None
    except ValueError:
        value = None
    if not isinstance(value, dict):
        return "unknown", f"sendTx HTTP {status}：应答不是 JSON，结果不明"
    code = value.get("code")
    if code == 200 and 200 <= status <= 299:
        if value.get("tx_hash") == expected_hash:
            return "accepted", ""
        return "unknown", "sendTx 收下了，但 tx_hash 缺失或与签名的不一致"
    if isinstance(code, int) and code != 200 and not (29_500 <= code <= 29_999) and 200 <= status <= 499:
        message = "".join(ch for ch in str(value.get("message") or "") if ch.isprintable())[:160]
        return "refused", f"sendTx 被 API 拒绝：HTTP {status}，业务码 {code} {message}".strip()
    return "unknown", f"sendTx HTTP {status}：应答意料之外（业务码 {code}），结果不明"


class _Fills:
    """推送来的、属于我们刚发出的订单的逐笔成交。只记登记过的客户订单号。"""

    def __init__(self, account: int):
        self.account = account
        self._trades: Dict[int, Dict[int, Dict[str, Any]]] = {}
        self._events: Dict[int, asyncio.Event] = {}

    def register(self, client_index: int) -> None:
        self._trades[client_index] = {}
        self._events[client_index] = asyncio.Event()

    def forget(self, client_index: int) -> None:
        self._trades.pop(client_index, None)
        self._events.pop(client_index, None)

    def record(self, trades: Any) -> None:
        rows: List[Any] = []
        if isinstance(trades, dict):
            for value in trades.values():
                if isinstance(value, list):
                    rows.extend(value)
        elif isinstance(trades, list):
            rows = trades
        for trade in rows:
            if not isinstance(trade, dict):
                continue
            try:
                if int(trade.get("bid_account_id", -1)) == self.account:
                    client = int(trade.get("bid_client_id") or 0)
                elif int(trade.get("ask_account_id", -1)) == self.account:
                    client = int(trade.get("ask_client_id") or 0)
                else:
                    continue
                trade_id = int(trade["trade_id"])
            except (KeyError, TypeError, ValueError):
                continue
            bucket = self._trades.get(client)
            if bucket is None:
                continue
            bucket[trade_id] = trade   # 同一笔推两次（重连）只算一次
            event = self._events.get(client)
            if event:
                event.set()

    def total(self, client_index: int, market_id: int, is_buy: bool,
              account_taker_tick: Optional[int]) -> Tuple[Decimal, Decimal, Optional[float]]:
        """(成交量, 成交额, 手续费)。市场或方向对不上的不算；手续费缺字段且账户费率不是 0 时给 None。"""
        size = Decimal(0)
        value = Decimal(0)
        fee: Optional[float] = 0.0
        for trade in (self._trades.get(client_index) or {}).values():
            try:
                we_buy = int(trade.get("bid_account_id", -1)) == self.account
                if int(trade["market_id"]) != market_id or we_buy != is_buy:
                    continue
                trade_size = Decimal(str(trade["size"]))
                usd = Decimal(str(trade["usd_amount"]))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            size += trade_size
            value += usd
            we_are_maker = (not we_buy) == bool(trade.get("is_maker_ask"))
            tick = trade.get("maker_fee" if we_are_maker else "taker_fee")
            if tick is None:
                tick = 0 if account_taker_tick == 0 else None   # Lighter 省略 0 值；付费账户缺字段就不下结论
            if tick is None or fee is None:
                fee = None
            else:
                fee += float(usd) * float(tick) / 1_000_000
        return size, value, fee

    async def wait(self, client_index: int, timeout: float) -> None:
        event = self._events.get(client_index)
        if event is None:
            await asyncio.sleep(timeout)
            return
        event.clear()
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass


class LighterBroker(Broker):
    venue = LT
    live = True
    FAST_WINDOW = 1.3        # sendTx 之后先等推送这么久，再开始查 REST
    POLL_EVERY = 0.6
    TOKEN_LIFE = 480.0

    def __init__(self, cfg: LighterConfig, pairs: Dict[str, Pair], *, base_url: str = LIGHTER_BASE_URL,
                 ws_url: str = LIGHTER_WS_URL, fill_timeout_sec: float = 6.0, keepalive_sec: float = 20.0,
                 timeout_sec: float = 8.0, chain_id: int = CHAIN_ID_RH):
        self.cfg = cfg
        self.pairs = pairs
        self.base_url = base_url.rstrip("/")
        self.ws_url = ws_url
        self.fill_timeout = fill_timeout_sec
        self.keepalive_sec = keepalive_sec
        self.timeout = aiohttp.ClientTimeout(total=timeout_sec)
        self.chain_id = chain_id
        self.account = int(cfg.account_index) if cfg.account_index is not None else -1
        self.key_index = int(cfg.api_key_index) if cfg.api_key_index is not None else -1
        self.by_market = {p.lt.market_id: s for s, p in pairs.items()}
        self.signer: Optional[LighterSigner] = None
        self.taker_fee_tick: Optional[int] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._fills = _Fills(self.account)
        self._feed_task: Optional[asyncio.Task] = None
        self._keepalive: Optional[asyncio.Task] = None
        self._feed_connected = False
        self._tx_lock = asyncio.Lock()
        self._nonce: Optional[int] = None
        self._nonce_dirty = True
        self._client_index = 0
        self._token: Tuple[float, str] = (0.0, "")
        self._prepared: Dict[str, Tuple[int, int]] = {}
        self._account_cache: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)
        self._last_send_at = 0.0
        self._order_session: Optional[aiohttp.ClientSession] = None
        self.tier = "standard"
        self.rest_limit, self.tx_limit = LIMITS["standard"]
        self._requests: Deque[float] = deque()      # 最近 60 秒里发出的 REST 请求（含 sendTx、WS 建连）
        self._txs: Deque[float] = deque()           # 最近 60 秒里的 sendTx
        self._limited_until = 0.0                   # 被 429 之后歇到什么时候
        self.stats = {"orders": 0, "unknown": 0, "rate_limited": 0, "last_error": ""}

    # ---------------------------------------------------------------- 连接
    async def start(self) -> None:
        if not self.cfg.complete:
            raise BrokerError("账户序号 / API key 序号 / API 私钥没填全")
        try:
            self.signer = LighterSigner.load(self.cfg.signer_lib, self.cfg.signer_sha256 or None)
            self.signer.create_client(self.cfg.api_private_key, self.chain_id, self.key_index, self.account)
        except SignerError as error:
            raise BrokerError(str(error))
        agent = {"User-Agent": "lighter-entropy-hedge/0.2"}
        self._session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=8, keepalive_timeout=75),
                                              headers=agent)
        self._order_session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=2, keepalive_timeout=75),
                                                    headers=agent)
        # 鉴权读一次账户费率：token 是用这把 API key 签的，读得通 = key、key 序号、账户序号三样对得上。
        try:
            limits = await self._get("accountLimits", {"account_index": str(self.account)}, auth=True)
        except BrokerError as error:
            raise BrokerError(
                f"鉴权没通过（{error}）。核对账户序号 / API key 序号 / API 私钥是不是 robinhoodchain.lighter.xyz "
                "这一套（主网的 key 不通用），以及这把 key 是不是已经在网页上建好了")
        tick = limits.get("current_taker_fee_tick") if isinstance(limits, dict) else None
        self.taker_fee_tick = int(tick) if isinstance(tick, (int, float)) and tick >= 0 else None
        # 账户档位：只有明确认出是付费档才放宽限频，认不出来一律按标准账户（最紧的那档）算。
        tier = " ".join(str(limits.get(key) or "") for key in ("user_tier", "user_tier_name")).strip().lower() \
            if isinstance(limits, dict) else ""
        paid = any(word in tier for word in ("premium", "plus", "builder", "advanced"))
        self.tier = tier or "standard"
        self.rest_limit, self.tx_limit = LIMITS_PAID if paid else LIMITS["standard"]
        await self._refresh_nonce()
        await self._warm()
        self._feed_task = asyncio.create_task(self._feed_loop())
        if self.keepalive_sec > 0:
            self._keepalive = asyncio.create_task(self._keep_warm())

    async def stop(self) -> None:
        for task in (self._feed_task, self._keepalive):
            if task:
                task.cancel()
        for session in (self._session, self._order_session):
            if session:
                await session.close()
        self._session = self._order_session = None

    async def _ping(self) -> None:
        assert self._order_session is not None
        async with self._order_session.get(self.base_url + "/", timeout=self.timeout) as resp:
            await resp.read()

    async def _warm(self) -> None:
        """让下单专用的两条连接都热着（两个请求同时发，各占一条）。根路径不在 /api/v1 下，不占限频额度。"""
        await asyncio.gather(self._ping(), self._ping(), return_exceptions=True)

    async def _keep_warm(self) -> None:
        while True:
            await asyncio.sleep(self.keepalive_sec)
            try:
                if not self._tx_lock.locked():
                    await self._warm()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                log.debug("Lighter 保活失败：%s", error)

    # ---------------------------------------------------------------- 限频额度（本地记账）
    def _spend(self, tx: bool = False) -> None:
        now = time.monotonic()
        self._requests.append(now)
        if tx:
            self._txs.append(now)

    def _used(self) -> Tuple[int, int]:
        cutoff = time.monotonic() - 60.0
        for log_ in (self._requests, self._txs):
            while log_ and log_[0] < cutoff:
                log_.popleft()
        return len(self._requests), len(self._txs)

    def headroom(self) -> int:
        """这一分钟里还能再发几个 REST 请求。"""
        if time.monotonic() < self._limited_until:
            return 0
        return self.rest_limit - self._used()[0]

    def _limited(self) -> None:
        self.stats["rate_limited"] += 1
        self._limited_until = time.monotonic() + 20.0

    def _auth_token(self) -> str:
        now = time.time()
        if now - self._token[0] < self.TOKEN_LIFE and self._token[1]:
            return self._token[1]
        assert self.signer is not None
        token = self.signer.auth_token(int(now) + 600, self.key_index, self.account)
        self._token = (now, token)
        return token

    async def _get(self, endpoint: str, params: Dict[str, str], auth: bool = False, retries: int = 2) -> Any:
        """只读请求。429 / 23000 / 5xx 退避重试；业务错误抛 BrokerError（文本不含任何凭据）。"""
        assert self._session is not None
        last = ""
        for attempt in range(retries + 1):
            headers = {}
            if auth:
                try:
                    headers["Authorization"] = self._auth_token()
                except SignerError as error:
                    raise BrokerError(str(error))
            self._spend()
            try:
                async with self._session.get(f"{self.base_url}/api/v1/{endpoint}", params=params, headers=headers,
                                             timeout=self.timeout) as resp:
                    status = resp.status
                    try:
                        data = await resp.json(content_type=None)
                    except (ValueError, aiohttp.ClientError):
                        data = None
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                last = f"{endpoint}: 网络错误 {type(error).__name__}"
                await asyncio.sleep(0.4 * (attempt + 1))
                continue
            code = data.get("code") if isinstance(data, dict) else None
            if status == 429 or code == 23000 or status in (500, 502, 503, 504):
                if status == 429 or code == 23000:
                    self._limited()
                last = f"{endpoint}: HTTP {status}（限频 / 服务端忙）"
                await asyncio.sleep(1.0 * (attempt + 1))
                continue
            if status != 200 or not isinstance(data, dict) or (code is not None and code != 200):
                message = "".join(ch for ch in str((data or {}).get("message") or "") if ch.isprintable())[:160] \
                    if isinstance(data, dict) else ""
                raise BrokerError(f"{endpoint}: HTTP {status} 业务码 {code} {message}".strip())
            return data
        raise BrokerError(last or f"{endpoint}: 失败")

    async def _refresh_nonce(self) -> None:
        data = await self._get("nextNonce", {"account_index": str(self.account),
                                             "api_key_index": str(self.key_index)})
        nonce = data.get("nonce")
        if not isinstance(nonce, int) or nonce < 0:
            raise BrokerError("nextNonce 没有给出合法的 nonce")
        self._nonce = nonce
        self._nonce_dirty = False

    def _next_client_index(self) -> int:
        now = int(time.time() * 1000)
        self._client_index = now if now > self._client_index else self._client_index + 1
        if self._client_index > MAX_CLIENT_INDEX:
            raise BrokerError("客户订单号超出 48 位上限")
        return self._client_index

    async def _send(self, signed: SignedTx) -> Tuple[str, str]:
        assert self._order_session is not None
        self._spend(tx=True)
        self._last_send_at = time.perf_counter()
        try:
            async with self._order_session.post(f"{self.base_url}/api/v1/sendTx",
                                          data={"tx_type": str(signed.tx_type), "tx_info": signed.tx_info},
                                          timeout=self.timeout) as resp:
                try:
                    body = await resp.read()
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    body = None
                return classify_send(resp.status, body, signed.tx_hash)
        except aiohttp.ClientConnectorError as error:
            return "refused", f"连不上 Lighter，没有发出：{type(error).__name__}"
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            return "unknown", f"sendTx 发出后出错（{type(error).__name__}），结果不明"

    async def _signed_send(self, sign) -> Tuple[str, str]:
        """拿 nonce → 签名 → 发一次。只有「明确因为 nonce 被拒」才重读 nonce 再发一次（那一笔确定没进队列）。"""
        async with self._tx_lock:
            for attempt in range(2):
                if self._nonce_dirty or self._nonce is None:
                    await self._refresh_nonce()
                assert self._nonce is not None
                signed = sign(self._nonce)
                kind, note = await self._send(signed)
                if kind == "accepted":
                    self._nonce += 1
                    return kind, note
                if kind == "unknown":
                    self._nonce_dirty = True
                    return kind, note
                if "429" in note:
                    self._limited()
                if attempt == 0 and "nonce" in note.lower():
                    self._nonce_dirty = True
                    continue
                return kind, note
            return "refused", "nonce 连续两次对不上（这把 API key 是不是还有别的程序在用？）"

    def why_not_ready(self) -> str:
        """现在发一张单会不会被耽搁或被拒。能发返回空串；否则返回原因（上层就不发这一对单）。"""
        if self._nonce is None or self._nonce_dirty:
            return "Lighter 的 nonce 还在重读"
        if self._tx_lock.locked():
            return "Lighter 上一笔还没发完"
        if time.monotonic() < self._limited_until:
            return "Lighter 刚被限频，歇 20 秒"
        requests, txs = self._used()
        if requests + ORDER_RESERVE > self.rest_limit:
            return f"Lighter 限频额度快用完了（这一分钟已发 {requests}/{self.rest_limit} 个请求），等额度回来"
        if txs + 2 > self.tx_limit:
            return f"Lighter 这一分钟已经下了 {txs} 笔（上限 {self.tx_limit}），等额度回来"
        return ""

    async def freshen(self) -> None:
        """nonce 脏了就现在读好：别拖到下一单发出前才读（那会多一次网络往返）。"""
        if not self._nonce_dirty or self._tx_lock.locked() or self._session is None:
            return
        async with self._tx_lock:
            if self._nonce_dirty:
                try:
                    await self._refresh_nonce()
                except BrokerError as error:
                    log.debug("重读 nonce 没成功：%s", error)

    # ---------------------------------------------------------------- 下单
    async def place_ioc(self, pair: Pair, is_buy: bool, qty: Decimal, limit_px: Decimal,
                        reduce_only: bool) -> LegResult:
        started = time.perf_counter()
        result = LegResult(venue=LT, status=REJECTED, is_buy=is_buy, req_qty=qty, limit_px=limit_px,
                           reduce_only=reduce_only, sent_wall_ms=int(time.time() * 1000))
        assert self.signer is not None
        try:
            base, rounded = lt_base_amount(qty, pair.lt, exact=reduce_only)
            price, bounded = lt_price_ticks(limit_px, pair.lt, is_buy)
            client_index = self._next_client_index()
        except (ValueError, ArithmeticError, BrokerError) as error:
            result.detail = f"没有发单：{error}"
            return result
        result.req_qty = rounded
        result.limit_px = bounded
        result.order_id = str(client_index)
        market = pair.lt.market_id
        self._fills.register(client_index)
        self.stats["orders"] += 1
        try:
            def sign(nonce: int) -> SignedTx:
                return self.signer.sign_ioc_order(market, client_index, base, price, not is_buy, reduce_only,
                                                  nonce, self.key_index, self.account)

            try:
                kind, note = await self._signed_send(sign)
            except (SignerError, BrokerError) as error:
                result.detail = f"没有发单：{error}"
                return result
            # 调用 → sendTx 请求写出（含排队等上一笔、必要时重读 nonce、签名）
            result.send_ms = (self._last_send_at - started) * 1000
            sent_at = time.perf_counter()
            if kind == "refused":
                result.detail = note
                return result
            if kind == "unknown":
                result.status = UNKNOWN
                result.detail = note
            await self._await_outcome(result, pair, client_index, sent_at)
            return result
        finally:
            if result.status == UNKNOWN:
                self.stats["unknown"] += 1
            if result.status in (REJECTED, UNKNOWN):
                self.stats["last_error"] = result.detail
                self._nonce_dirty = True
            elif result.status != FILLED:
                self._nonce_dirty = True      # 被撮合端撤掉 / 拒掉的单 nonce 用没用掉不一定：下一单重读
            self._fills.forget(client_index)
            result.done_ms = (time.perf_counter() - started) * 1000

    async def _remote_order(self, client_index: int) -> Optional[Dict[str, Any]]:
        data = await self._get("accountOrders", {"account_index": str(self.account),
                                                 "client_order_indexes": str(client_index)}, auth=True, retries=0)
        rows = data.get("orders") or []
        if len(rows) > 1:
            raise BrokerError("客户订单号查到多张单")
        if not rows:
            return None
        row = rows[0]
        if int(row.get("client_order_index", -1)) != client_index or \
                int(row.get("owner_account_index", -1)) != self.account:
            raise BrokerError("订单查询返回了别的账户或别的订单号")
        return row

    def _from_push(self, result: LegResult, pair: Pair, client_index: int) -> Decimal:
        size, value, fee = self._fills.total(client_index, pair.lt.market_id, result.is_buy, self.taker_fee_tick)
        if size > 0:
            result.filled_qty = size
            result.avg_px = float(value / size)
            result.fee_usd = fee
        return size

    async def _await_outcome(self, result: LegResult, pair: Pair, client_index: int, sent_at: float) -> None:
        """sendTx 之后：先等成交推送（全成交最快），再查订单终态（没成交 / 部分成交只有它能确认）。"""
        accepted = result.status != UNKNOWN
        deadline = sent_at + self.fill_timeout
        while time.perf_counter() < sent_at + self.FAST_WINDOW:
            if self._from_push(result, pair, client_index) >= result.req_qty:
                result.status = FILLED
                result.detail = ""
                return
            await self._fills.wait(client_index, min(0.25, max(0.01, sent_at + self.FAST_WINDOW - time.perf_counter())))
        problem = ""
        while time.perf_counter() < deadline:
            try:
                row = await self._remote_order(client_index)
            except BrokerError as error:
                row = None
                problem = str(error)
            pushed = self._from_push(result, pair, client_index)
            if pushed >= result.req_qty:
                result.status = FILLED
                result.detail = ""
                return
            if row is not None:
                status = str(row.get("status") or "")
                if status == "filled" or status.startswith("canceled"):
                    try:
                        filled = Decimal(str(row.get("filled_base_amount") or "0"))
                        quote = Decimal(str(row.get("filled_quote_amount") or "0"))
                    except ArithmeticError:
                        filled, quote = Decimal(0), Decimal(0)
                    if filled > 0:
                        if filled != pushed:            # 推送没到齐：价格按订单的累计成交额算，手续费留给上层估
                            result.fee_usd = None
                        result.filled_qty = filled
                        result.avg_px = float(quote / filled)
                        result.status = FILLED if filled >= result.req_qty else PARTIAL
                        result.detail = "" if result.status == FILLED else f"只成交了一部分（{status}）"
                    elif status in NO_LIQUIDITY:
                        result.status = UNFILLED
                        result.detail = f"限价内没有对手盘（{status}）"
                    else:
                        result.status = REJECTED
                        result.detail = f"被 Lighter 撮合端拒绝：{status}"
                    result.order_id = f"{client_index}/{row.get('order_index', '')}"
                    return
            await self._fills.wait(client_index, min(self.POLL_EVERY, max(0.01, deadline - time.perf_counter())))
        pushed = self._from_push(result, pair, client_index)
        if pushed > 0:
            # IOC 是一次撮合完的：推送里已经有成交、之后几秒没有新的，就是这么多。
            result.status = FILLED if pushed >= result.req_qty else PARTIAL
            result.detail = f"成交推送显示成交 {pushed}，但订单终态 {self.fill_timeout:g} 秒内没查到（{problem or '还查不到'}）"
            return
        result.status = UNKNOWN
        result.detail = (("sendTx 已被收下，" if accepted else result.detail + "；") +
                         f"{self.fill_timeout:g} 秒内既没有成交推送也查不到订单（{problem or '还查不到'}），结果不明")

    # ---------------------------------------------------------------- 成交推送
    async def _feed_loop(self) -> None:
        failures = 0
        while True:
            try:
                self._spend()                       # 建 WebSocket 连接也占一个 REST 额度
                async with websockets.connect(self.ws_url, ping_interval=None, max_size=None, open_timeout=15) as ws:
                    await ws.send(json.dumps({"type": "subscribe", "channel": f"account_all_trades/{self.account}"}))
                    last_ping = time.monotonic()
                    while True:
                        try:
                            text = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            text = None
                        if time.monotonic() - last_ping >= 25:
                            await ws.send('{"type":"ping"}')
                            last_ping = time.monotonic()
                        if text is None:
                            continue
                        try:
                            msg = json.loads(text)
                        except ValueError:
                            continue
                        kind = msg.get("type")
                        if kind == "subscribed/account_all_trades":
                            # 订阅时的快照是以前的成交；我们等的是刚发出的单，只认之后的更新。
                            self._feed_connected = True
                            failures = 0
                            log.info("Lighter 成交推送已连上")
                        elif kind == "update/account_all_trades":
                            self._fills.record(msg.get("trades"))
                        elif kind == "error" or "error" in msg:
                            raise RuntimeError(f"服务端报错：{str(msg)[:160]}")
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 —— 推送断了照样能交易（确认走 REST，慢约 1 秒）
                if self._feed_connected or failures == 0:
                    log.warning("Lighter 成交推送断了（确认改走 REST，慢约 1 秒）：%s", str(error)[:160])
            self._feed_connected = False
            await asyncio.sleep(min(30, 1 << min(failures, 5)))
            failures += 1

    # ---------------------------------------------------------------- 账户 / 杠杆
    async def _account(self, max_age: float = 0.0) -> Dict[str, Any]:
        cached_at, cached = self._account_cache
        if cached is not None and time.monotonic() - cached_at <= max_age:
            return cached
        data = await self._get("account", {"by": "index", "value": str(self.account)})
        accounts = data.get("accounts") or []
        if len(accounts) != 1 or int(accounts[0].get("index", accounts[0].get("account_index", -1))) != self.account:
            raise BrokerError("account 接口没有返回恰好这一个账户")
        self._account_cache = (time.monotonic(), accounts[0])
        return accounts[0]

    async def positions(self) -> Dict[str, VenuePosition]:
        account = await self._account()
        out: Dict[str, VenuePosition] = {}
        for row in account.get("positions") or []:
            try:
                symbol = self.by_market.get(int(row.get("market_id", -1)))
                size = Decimal(str(row.get("position") or "0"))
                sign = int(row.get("sign") or 0)
            except (TypeError, ValueError, ArithmeticError):
                continue
            if symbol is None or size == 0:
                continue
            if sign not in (1, -1):
                raise BrokerError(f"Lighter {symbol} 持仓的方向字段读不懂（sign={row.get('sign')!r}）")
            out[symbol] = VenuePosition(qty=size * sign, entry_px=float(row.get("avg_entry_price") or 0),
                                        info={"margin_mode": row.get("margin_mode"),
                                              "initial_margin_fraction": row.get("initial_margin_fraction"),
                                              "liquidation_price": row.get("liquidation_price")})
        return out

    async def balance(self) -> Dict[str, Any]:
        account = await self._account(max_age=3.0)     # 刚读过持仓的话用同一份，省一个请求
        return {"account_index": self.account, "api_key_index": self.key_index,
                "l1_address": account.get("l1_address"),
                "collateral": float(account.get("collateral") or 0),
                "available_balance": float(account.get("available_balance") or 0),
                "total_asset_value": float(account.get("total_asset_value") or 0),
                "taker_fee_tick": self.taker_fee_tick,
                "note": "保证金币种是 USDG（Robinhood Chain）"}

    async def prepare(self, pair: Pair, leverage: int) -> None:
        want_lev = max(1, min(int(leverage), pair.lt.max_leverage))
        try:
            imf = margin_fraction(want_lev, pair.lt.min_imf)
        except ValueError as error:
            raise BrokerError(f"Lighter {pair.symbol}：{error}")
        mode = MARGIN_CROSS if self.cfg.margin_mode == "cross" and not pair.lt.only_isolated else MARGIN_ISOLATED
        if self._prepared.get(pair.symbol) == (imf, mode):
            return
        market = pair.lt.market_id

        def matches(account: Dict[str, Any]) -> bool:
            for row in account.get("positions") or []:
                try:
                    if int(row.get("market_id", -1)) == market and int(row.get("margin_mode", -1)) == mode and \
                            Decimal(str(row.get("initial_margin_fraction"))) == Decimal(imf) / Decimal(100):
                        return True
                except (TypeError, ValueError, ArithmeticError):
                    continue
            return False

        if matches(await self._account(max_age=5.0)):
            self._prepared[pair.symbol] = (imf, mode)
            return
        assert self.signer is not None
        try:
            kind, note = await self._signed_send(
                lambda nonce: self.signer.sign_update_leverage(market, imf, mode, nonce, self.key_index, self.account))
        except SignerError as error:
            raise BrokerError(f"Lighter {pair.symbol} 设杠杆签名失败：{error}")
        if kind != "accepted":
            raise BrokerError(f"Lighter {pair.symbol} 设 {want_lev}x 没成功：{note}")
        for _ in range(5):
            await asyncio.sleep(0.7)
            if matches(await self._account()):
                self._prepared[pair.symbol] = (imf, mode)
                return
        self._nonce_dirty = True
        raise BrokerError(f"Lighter {pair.symbol} 的杠杆 / 保证金模式读回没确认，这次不下单")

    def health(self) -> Dict[str, Any]:
        requests, txs = self._used()
        return {"mode": "live", "account_index": self.account, "api_key_index": self.key_index,
                "fill_feed": self._feed_connected, "taker_fee_tick": self.taker_fee_tick, "tier": self.tier,
                "requests_1m": requests, "rest_limit": self.rest_limit, "orders_1m": txs, "tx_limit": self.tx_limit,
                "signer": self.signer.version if self.signer else None, **self.stats}
