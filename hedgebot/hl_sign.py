"""Hyperliquid L1 action 签名（Entropy = Hyperliquid 的 HIP-3 dex `io`，签名方式与主站完全一样）。

规则来自官方文档与官方 Python SDK `hyperliquid/utils/signing.py::sign_l1_action`：
  1. action 用 MessagePack 序列化（**键顺序就是签名的一部分**，所以 action 必须按固定顺序构造 dict）
  2. 后面接 nonce（8 字节大端）+ vault 标记（没有 vault = 0x00）
  3. keccak256 得到 connectionId，放进「phantom agent」{source: "a"(主网), connectionId}
  4. 按 EIP-712 签名：domain = {name: "Exchange", version: "1", chainId: 1337, verifyingContract: 0x0}

tests/test_hl_sign.py 用上游 arb-bot 单测里的官方向量核对（官方 Rust SDK 公布的签名向量 + 官方 Python 算法的
action hash 夹具），并可选地和 pip 安装的官方 SDK 逐字节对比。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import msgpack
from coincurve import PrivateKey
from Crypto.Hash import keccak


def keccak256(data: bytes) -> bytes:
    h = keccak.new(digest_bits=256)
    h.update(data)
    return h.digest()


_DOMAIN_TYPEHASH = keccak256(
    b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
)
_AGENT_TYPEHASH = keccak256(b"Agent(string source,bytes32 connectionId)")
_DOMAIN_SEPARATOR = keccak256(
    _DOMAIN_TYPEHASH
    + keccak256(b"Exchange")
    + keccak256(b"1")
    + (1337).to_bytes(32, "big")
    + bytes(32)  # verifyingContract = 0x000…0（address 左补零到 32 字节）
)
_SOURCE_MAINNET = keccak256(b"a")
_SOURCE_TESTNET = keccak256(b"b")


def action_hash(action: Dict[str, Any], nonce: int, vault_address: Optional[str] = None,
                expires_after: Optional[int] = None) -> bytes:
    data = msgpack.packb(action)
    data += int(nonce).to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01" + bytes.fromhex(vault_address[2:] if vault_address.startswith("0x") else vault_address)
    if expires_after is not None:
        data += b"\x00" + int(expires_after).to_bytes(8, "big")
    return keccak256(data)


def signing_digest(connection_id: bytes, mainnet: bool = True) -> bytes:
    struct_hash = keccak256(_AGENT_TYPEHASH + (_SOURCE_MAINNET if mainnet else _SOURCE_TESTNET) + connection_id)
    return keccak256(b"\x19\x01" + _DOMAIN_SEPARATOR + struct_hash)


def _load_key(private_key: str) -> PrivateKey:
    raw = private_key.strip()
    if raw.startswith(("0x", "0X")):
        raw = raw[2:]
    if len(raw) != 64:
        raise ValueError("Hyperliquid 私钥必须是 32 字节十六进制（64 个字符，可带 0x）")
    return PrivateKey(bytes.fromhex(raw))


def sign_digest(private_key: str, digest: bytes) -> Dict[str, Any]:
    sig = _load_key(private_key).sign_recoverable(digest, hasher=None)  # r(32) | s(32) | recid(1)
    return {"r": "0x" + sig[:32].hex(), "s": "0x" + sig[32:64].hex(), "v": 27 + sig[64]}


def sign_l1_action(private_key: str, action: Dict[str, Any], nonce: int,
                   vault_address: Optional[str] = None, expires_after: Optional[int] = None,
                   mainnet: bool = True) -> Dict[str, Any]:
    connection = action_hash(action, nonce, vault_address, expires_after)
    return sign_digest(private_key, signing_digest(connection, mainnet))


def address_of(private_key: str) -> str:
    """私钥对应的以太坊地址（小写 0x…）。API 钱包（agent）的地址，不是交易账户地址。"""
    pub = _load_key(private_key).public_key.format(compressed=False)  # 0x04 | X | Y
    return "0x" + keccak256(pub[1:])[12:].hex()


# ---- action 构造（键顺序与官方 SDK 一致，不能改）----

def order_action(asset: int, is_buy: bool, price: str, size: str, reduce_only: bool,
                 cloid: Optional[str] = None, tif: str = "Ioc") -> Dict[str, Any]:
    wire: Dict[str, Any] = {
        "a": asset,
        "b": is_buy,
        "p": price,
        "s": size,
        "r": reduce_only,
        "t": {"limit": {"tif": tif}},
    }
    if cloid is not None:
        wire["c"] = cloid
    return {"type": "order", "orders": [wire], "grouping": "na"}


def update_leverage_action(asset: int, is_cross: bool, leverage: int) -> Dict[str, Any]:
    return {"type": "updateLeverage", "asset": asset, "isCross": is_cross, "leverage": leverage}
