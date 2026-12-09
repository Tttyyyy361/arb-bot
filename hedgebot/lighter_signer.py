"""Lighter 签名：委托官方签名库（elliottech/lighter-go 发布的 lighter-signer-linux-amd64.so），绝不自己实现。

- 加载前校验 SHA-256，只认下面登记过的官方 release 文件（也可以在配置里显式登记别的版本）。
- 函数签名来自各版本 release 附带的头文件（lighter-signer-linux-amd64.h）：
    CreateClient(url, privateKey, chainId, apiKeyIndex, accountIndex) -> char* (错误文本或 NULL)
    CreateAuthToken(deadline, apiKeyIndex, accountIndex) -> {str, err}
    SignCreateOrder(marketIndex, clientOrderIndex, baseAmount, price, isAsk, orderType, timeInForce,
                    reduceOnly, triggerPrice, orderExpiry, integratorAccountIndex, integratorTakerFee,
                    integratorMakerFee, selfTradeBehaviorMode, selfTradeEqualityMode, skipNonce,
                    nonce, apiKeyIndex, accountIndex) -> {txType, txInfo, txHash, messageToSign, err}
    SignUpdateLeverage(marketIndex, initialMarginFraction, marginMode, skipNonce, nonce, apiKeyIndex, accountIndex)
    SignCancelOrder(marketIndex, orderIndex, skipNonce, nonce, apiKeyIndex, accountIndex)
    Free(ptr)
  v1.0.11 起 marketIndex 从 int 加宽成 long long（其余不变），这里按版本选参数类型。
- 2026-12-04（v1.0.14）起 Lighter 新生成的 API key 是 ECDSA 的，老的 Schnorr key 仍可用；
  v1.0.10 只认 Schnorr key，所以默认用 v1.0.16（两种 key 都支持）。
- Robinhood Chain 部署的签名链 ID = 466324（主网 304），USDG 保证金。
- CreateClient 的 url 传 NULL：签名库自己不发任何 HTTP，nonce 全部由我们显式给。
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import threading
from dataclasses import dataclass
from typing import Dict, Optional

CHAIN_ID_RH = 466_324
CHAIN_ID_MAINNET = 304

# 官方 release 的 lighter-signer-linux-amd64.so（SHA-256 与 GitHub release 资产摘要一致）。
# wide_market: marketIndex 是否 long long。
KNOWN_SIGNERS: Dict[str, Dict[str, object]] = {
    "94e528bfd965801de24a5feb7fd63730c120455bce0989b7c54abb62c9d6e69e": {"version": "v1.0.16", "wide_market": True},
    "1022a277cbb8fb9647886a611bc02151ad28cdbc5a02f7ac6416faa2898be392": {"version": "v1.0.10", "wide_market": False},
}
DEFAULT_SIGNER_VERSION = "v1.0.16"
SIGNER_URL = "https://github.com/elliottech/lighter-go/releases/download/{version}/lighter-signer-linux-amd64.so"

TX_CREATE_ORDER = 14
TX_CANCEL_ORDER = 15
TX_UPDATE_LEVERAGE = 20

ORDER_TYPE_LIMIT = 0
TIF_IOC = 0
MARGIN_CROSS = 0
MARGIN_ISOLATED = 1


class SignerError(RuntimeError):
    pass


class _StrOrErr(ctypes.Structure):
    _fields_ = [("str", ctypes.c_void_p), ("err", ctypes.c_void_p)]


class _SignedTx(ctypes.Structure):
    _fields_ = [
        ("txType", ctypes.c_uint8),
        ("txInfo", ctypes.c_void_p),
        ("txHash", ctypes.c_void_p),
        ("messageToSign", ctypes.c_void_p),
        ("err", ctypes.c_void_p),
    ]


@dataclass
class SignedTx:
    tx_type: int
    tx_info: str
    tx_hash: str


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


_LOCK = threading.Lock()
_LOADED: Dict[str, "LighterSigner"] = {}


class LighterSigner:
    """进程内每个库文件只加载一次（Go 运行时不能 dlclose）。"""

    def __init__(self, lib_path: str, extra_sha256: Optional[str] = None):
        path = os.path.abspath(os.path.expanduser(lib_path))
        if not os.path.isfile(path):
            raise SignerError(
                f"找不到 Lighter 签名库 {path}。运行 ./install.sh 会自动下载并校验官方 {DEFAULT_SIGNER_VERSION}。"
            )
        digest = file_sha256(path)
        info = KNOWN_SIGNERS.get(digest)
        if info is None and extra_sha256 and extra_sha256.strip().lower() == digest:
            info = {"version": "custom", "wide_market": True}
        if info is None:
            raise SignerError(
                "Lighter 签名库的 SHA-256 不在官方 release 名单里，拒绝加载。\n"
                f"  文件: {path}\n  实际: {digest}\n"
                "  认可: " + ", ".join(f"{v['version']}={k[:12]}…" for k, v in KNOWN_SIGNERS.items()) + "\n"
                "  确认是你自己核对过的官方新版，就在 config.yaml 的 lighter.signer_sha256 里填上这个值。"
            )
        self.path = path
        self.sha256 = digest
        self.version = str(info["version"])
        market_t = ctypes.c_int64 if info["wide_market"] else ctypes.c_int32
        lib = ctypes.CDLL(path)
        self._lib = lib

        self._free = lib.Free
        self._free.argtypes = [ctypes.c_void_p]
        self._free.restype = None

        self._create = lib.CreateClient
        self._create.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int32, ctypes.c_int32, ctypes.c_int64]
        self._create.restype = ctypes.c_void_p

        self._auth = lib.CreateAuthToken
        self._auth.argtypes = [ctypes.c_int64, ctypes.c_int32, ctypes.c_int64]
        self._auth.restype = _StrOrErr

        self._order = lib.SignCreateOrder
        self._order.argtypes = [
            market_t,          # marketIndex
            ctypes.c_int64,    # clientOrderIndex
            ctypes.c_int64,    # baseAmount
            ctypes.c_int32,    # price（Go 里转成 uint32）
            ctypes.c_int32,    # isAsk
            ctypes.c_int32,    # orderType
            ctypes.c_int32,    # timeInForce
            ctypes.c_int32,    # reduceOnly
            ctypes.c_int32,    # triggerPrice
            ctypes.c_int64,    # orderExpiry
            ctypes.c_int64,    # integratorAccountIndex
            ctypes.c_int32,    # integratorTakerFee
            ctypes.c_int32,    # integratorMakerFee
            ctypes.c_uint8,    # selfTradeBehaviorMode
            ctypes.c_uint8,    # selfTradeEqualityMode
            ctypes.c_uint8,    # skipNonce
            ctypes.c_int64,    # nonce
            ctypes.c_int32,    # apiKeyIndex
            ctypes.c_int64,    # accountIndex
        ]
        self._order.restype = _SignedTx

        self._leverage = lib.SignUpdateLeverage
        self._leverage.argtypes = [market_t, ctypes.c_int32, ctypes.c_int32, ctypes.c_uint8,
                                   ctypes.c_int64, ctypes.c_int32, ctypes.c_int64]
        self._leverage.restype = _SignedTx

        self._cancel = lib.SignCancelOrder
        self._cancel.argtypes = [market_t, ctypes.c_int64, ctypes.c_uint8,
                                 ctypes.c_int64, ctypes.c_int32, ctypes.c_int64]
        self._cancel.restype = _SignedTx

    @classmethod
    def load(cls, lib_path: str, extra_sha256: Optional[str] = None) -> "LighterSigner":
        key = os.path.abspath(os.path.expanduser(lib_path))
        with _LOCK:
            signer = _LOADED.get(key)
            if signer is None:
                signer = cls(lib_path, extra_sha256)
                _LOADED[key] = signer
            return signer

    # ---- C 字符串：读出来再用库自己的 Free 释放 ----
    def _take(self, ptr: Optional[int]) -> Optional[str]:
        if not ptr:
            return None
        try:
            return ctypes.string_at(ptr).decode("utf-8", "replace")
        finally:
            self._free(ptr)

    def _signed(self, raw: _SignedTx, expected: int) -> SignedTx:
        info = self._take(raw.txInfo)
        tx_hash = self._take(raw.txHash)
        message = self._take(raw.messageToSign)
        error = self._take(raw.err)
        if error:
            raise SignerError(f"官方签名库拒绝签名：{error}")
        if message:
            raise SignerError("签名库要求额外的 L1 签名（不该出现在下单 / 调杠杆里），不发送")
        if raw.txType != expected:
            raise SignerError(f"签名库返回的交易类型 {raw.txType} 不是预期的 {expected}")
        if not info or not tx_hash:
            raise SignerError("签名库没有返回交易内容")
        return SignedTx(tx_type=int(raw.txType), tx_info=info, tx_hash=tx_hash)

    # ---- 对外 ----
    def create_client(self, api_private_key: str, chain_id: int, api_key_index: int, account_index: int) -> None:
        key = api_private_key.strip()
        if key.startswith(("0x", "0X")):
            key = key[2:]
        with _LOCK:  # CreateClient 会写库里的全局 chainId，串行化
            err = self._take(self._create(None, key.encode(), int(chain_id), int(api_key_index), int(account_index)))
        if err:
            raise SignerError(f"官方签名库无法初始化这把 API key：{err}")

    def auth_token(self, deadline_unix: int, api_key_index: int, account_index: int) -> str:
        raw = self._auth(int(deadline_unix), int(api_key_index), int(account_index))
        token, err = self._take(raw.str), self._take(raw.err)
        if err or not token:
            raise SignerError(f"官方签名库无法生成鉴权 token：{err or '空'}")
        return token

    def sign_ioc_order(self, market: int, client_order_index: int, base_amount: int, price: int,
                       is_ask: bool, reduce_only: bool, nonce: int,
                       api_key_index: int, account_index: int) -> SignedTx:
        """限价 IOC（orderType=0, timeInForce=0, orderExpiry=0），不带集成商费。"""
        if not (0 < price < 2 ** 32):
            raise SignerError("价格超出 uint32 范围")
        if base_amount <= 0:
            raise SignerError("数量必须为正")
        raw = self._order(
            int(market), int(client_order_index), int(base_amount),
            ctypes.c_int32(price & 0xFFFFFFFF).value,   # C 是 int，Go 转 uint32：保留全部 32 位
            1 if is_ask else 0, ORDER_TYPE_LIMIT, TIF_IOC, 1 if reduce_only else 0,
            0, 0,          # triggerPrice, orderExpiry
            0, 0, 0,       # integrator
            0, 0,          # selfTrade 模式（默认）
            0,             # skipNonce
            int(nonce), int(api_key_index), int(account_index),
        )
        return self._signed(raw, TX_CREATE_ORDER)

    def sign_update_leverage(self, market: int, initial_margin_fraction: int, margin_mode: int,
                             nonce: int, api_key_index: int, account_index: int) -> SignedTx:
        raw = self._leverage(int(market), int(initial_margin_fraction), int(margin_mode), 0,
                             int(nonce), int(api_key_index), int(account_index))
        return self._signed(raw, TX_UPDATE_LEVERAGE)

    def sign_cancel(self, market: int, order_index: int, nonce: int,
                    api_key_index: int, account_index: int) -> SignedTx:
        raw = self._cancel(int(market), int(order_index), 0, int(nonce), int(api_key_index), int(account_index))
        return self._signed(raw, TX_CANCEL_ORDER)


def margin_fraction(leverage: int, minimum: int) -> int:
    """杠杆 -> 初始保证金率（万分之一为单位，向上取整，绝不超过所要的风险）。"""
    if leverage < 1 or minimum <= 0:
        raise ValueError("杠杆或市场保证金下限不合法")
    fraction = -(-10_000 // int(leverage))
    if fraction < minimum or fraction > 10_000:
        raise ValueError(f"杠杆 {leverage}x 超过这个市场允许的上限（最低保证金率 {minimum / 100:.2f}%）")
    return fraction
