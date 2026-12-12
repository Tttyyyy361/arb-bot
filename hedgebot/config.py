"""设置与凭据。都存在 data/ 下，由网页面板读写。

  data/settings.json   策略参数（不含任何密钥）
  data/secrets.json    两家的账户与 API 私钥。权限 0600；任何接口都不会把私钥读回给浏览器，日志里也不会出现。

凭据只收「只能下单、不能提币」的那种：
  Entropy / Hyperliquid：账户地址 + **API 钱包**的私钥（app.hyperliquid.xyz/API 生成并授权）。主钱包私钥一律不收。
  Lighter：账户序号 + API key 序号 + 这把 API key 的私钥。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


class ConfigError(ValueError):
    pass


@dataclass
class HyperliquidConfig:
    dexes: List[str] = field(default_factory=lambda: ["io"])
    account_address: str = ""
    api_private_key: str = ""
    margin_mode: str = "isolated"          # io 上大多数合约只允许逐仓

    @property
    def complete(self) -> bool:
        return bool(self.account_address and self.api_private_key)


@dataclass
class LighterConfig:
    account_index: Optional[int] = None
    api_key_index: Optional[int] = None
    api_private_key: str = ""
    signer_lib: str = "./lib/lighter-signer-linux-amd64.so"
    signer_sha256: str = ""
    margin_mode: str = "cross"

    @property
    def complete(self) -> bool:
        # 序号可以是 0，不能用「真值」判断
        return self.account_index is not None and self.api_key_index is not None and bool(self.api_private_key)


# ---------------------------------------------------------------- 文件读写

def load_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path: str, data: Dict[str, Any]) -> None:
    """原子替换，权限 0600。"""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 策略参数

# 名字: (类型, 默认, 下限, 上限, 面板上的叫法)
NUMBERS = {
    "profit_bp": (float, 1.0, -50.0, 500.0, "每单利润"),
    "order_usd": (float, 50.0, 11.0, 1_000_000.0, "单笔金额"),
    "max_units": (int, 10, 1, 2000, "最多几单"),
    "leverage": (int, 3, 1, 50, "杠杆"),
    "fee_rebate_pct": (float, 0.0, 0.0, 100.0, "Entropy 手续费返还"),
    "sync_ms": (float, 5.0, 0.1, 5000.0, "同步窗口"),
    "slippage_bp": (float, 20.0, 0.5, 500.0, "限价保护"),
    "hl_tol_bp": (float, 0.0, 0.0, 20.0, "Entropy 限价余量"),
    "baseline_samples": (int, 1000, 50, 20000, "基准样本数"),
    "baseline_interval_ms": (int, 500, 50, 60000, "采样间隔"),
    "cooldown_ms": (int, 1000, 0, 600000, "两单间隔"),
    "depth_factor": (float, 2.0, 1.0, 50.0, "深度倍数"),
    "dust_usd": (float, 11.0, 0.0, 1000.0, "两腿容差"),
    "max_daily_loss_usd": (float, 0.0, 0.0, 1_000_000.0, "当日亏损上限"),
    "max_entry_bp": (float, 80.0, 1.0, 5000.0, "价差上限"),
    "max_rejects": (int, 3, 1, 100, "连续被拒几次就停"),
}
CHOICES = {"mode": ("paper", "live"), "exec_mode": ("hl_first", "both")}
SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,23}$")


@dataclass
class Settings:
    mode: str = "paper"                # paper = 纸面；live = 实盘
    symbol: str = ""                   # 做哪个币（一次只做一个）
    profit_bp: float = 1.0             # 每单要赚多少 bp（可以填负数：认一点成本换成交量）
    order_usd: float = 50.0            # 每单每条腿的名义（美元）
    max_units: int = 10                # 最多叠几单；到了就只平不开
    leverage: int = 3
    fee_rebate_pct: float = 0.0        # Entropy 手续费事后返还的比例（占你付的手续费的百分比）；只用来算利润
    # hl_first（默认）= 先发 Entropy，按它实际成交了多少再发 Lighter：Entropy 没成交 / 只成交一部分都不会留下单腿。
    #   Lighter 那条腿晚发一个 Entropy 下单到确认的时间（实盘中位约 0.75 秒）。
    # both = 两条腿同时发：Entropy 没成交 / 只成交一部分时就是单腿。实盘 120 次对比没有改善（丢价的是 Entropy 那条腿）。
    #   tight 开着时不生效（紧限价下 Entropy 经常不成交，只能先 Entropy）。
    exec_mode: str = "hl_first"
    # Entropy 紧限价（默认开）：Entropy 那张单的限价 = 信号那一刻看到的价（± hl_tol_bp）。价还在才成交，不在这一单作废
    #   （没有仓位、没有手续费，Lighter 不发）。开仓、平仓都这样；「立即全平」不走这套。关掉 = Entropy 也用 slippage_bp。
    tight: bool = True
    hl_tol_bp: float = 0.0             # 紧限价允许比看到的价差多少 bp；0 = 严格按看到的价
    sync_ms: float = 5.0               # 两家最新行情的到达时间差 <= 它才算同步样本
    lag_guard: bool = True             # 防假同步
    two_way: bool = True               # 手里有单时反方向的信号也做：平掉一单（亏着也平）；关掉 = 只等这一单自己够门槛
    slippage_bp: float = 20.0          # IOC 限价 = 盘口吃到的最差一档 ± 它（最差能接受的价，不是成交价）
    baseline_samples: int = 1000       # 启动后先采这么多个基差样本；正常基差 = 最近这么多个的中位数
    baseline_interval_ms: int = 500    # 多久采一个（1000 个 × 0.5 秒 ≈ 最近 8 分钟）
    cooldown_ms: int = 1000            # 两次下单之间至少隔多久
    depth_factor: float = 2.0          # 盘口限价以内的量 >= 下单量 × 它才发单（防止只成交一部分）
    dust_usd: float = 11.0             # 两条腿成交量差折成美元不到它，算对冲好了（交易所最小下单额约 10 美元）
    max_daily_loss_usd: float = 0.0    # 当天（UTC）已实现亏损到这个数就不再开仓；0 = 不限
    max_entry_bp: float = 80.0         # 价差大得离谱（一边盘口冻住 / 熔断）不开
    max_rejects: int = 3               # 连续几次「两边都被拒」就停下来等人看

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def validated(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """把面板传来的改动校验成 {字段: 值}；不认识的字段忽略，值不合法抛 ConfigError。"""
        out: Dict[str, Any] = {}
        for key, value in (raw or {}).items():
            if key in NUMBERS:
                kind, _, lo, hi, label = NUMBERS[key]
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    raise ConfigError(f"「{label}」要填数字")
                if number != number or not (lo <= number <= hi):
                    raise ConfigError(f"「{label}」要在 {lo:g} ~ {hi:g} 之间")
                if kind is int:
                    if number != int(number):
                        raise ConfigError(f"「{label}」要填整数")
                    number = int(number)
                out[key] = number
            elif key in CHOICES:
                if value not in CHOICES[key]:
                    raise ConfigError(f"{key} 只能是 {' / '.join(CHOICES[key])}")
                out[key] = value
            elif key in ("lag_guard", "two_way", "tight"):
                out[key] = bool(value)
            elif key == "symbol":
                text = str(value or "").strip().upper()
                if text and not SYMBOL_RE.match(text):
                    raise ConfigError("币种名字不合法")
                out[key] = text
        return out

    def apply(self, changes: Dict[str, Any]) -> None:
        for key, value in changes.items():
            setattr(self, key, value)

    @classmethod
    def load(cls, path: str) -> "Settings":
        settings = cls()
        raw = load_json(path)
        for key, value in raw.items():        # 一项坏了不连累别的
            try:
                settings.apply(settings.validated({key: value}))
            except ConfigError:
                continue
        return settings

    def save(self, path: str) -> None:
        save_json(path, self.to_dict())


# ---------------------------------------------------------------- 凭据

HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _hex_key(value: Any, label: str, lengths: range) -> str:
    text = str(value or "").strip()
    if text.startswith(("0x", "0X")):
        text = text[2:]
    if not text or not HEX_RE.match(text) or len(text) % 2 or len(text) not in lengths:
        raise ConfigError(f"{label} 的格式不对（要十六进制）")
    return text.lower()


@dataclass
class Secrets:
    hl_account: str = ""
    hl_api_key: str = ""
    lt_account_index: Optional[int] = None
    lt_api_key_index: Optional[int] = None
    lt_api_key: str = ""

    @property
    def complete(self) -> bool:
        return bool(self.hl_account and self.hl_api_key and self.lt_api_key
                    and self.lt_account_index is not None and self.lt_api_key_index is not None)

    def merged(self, raw: Dict[str, Any]) -> "Secrets":
        """面板提交的表单 -> 新的一份。私钥栏留空 = 沿用已保存的。"""
        raw = raw or {}
        new = Secrets(**asdict(self))
        if "hl_account" in raw:
            address = str(raw.get("hl_account") or "").strip()
            if address and not (address.startswith("0x") and len(address) == 42 and HEX_RE.match(address[2:])):
                raise ConfigError("Entropy 账户地址要是 0x 开头的 42 位地址")
            new.hl_account = address.lower()
        if str(raw.get("hl_api_key") or "").strip():
            new.hl_api_key = _hex_key(raw["hl_api_key"], "Entropy API 钱包私钥", range(64, 65))
        for key, label, hi in (("lt_account_index", "Lighter 账户序号", 1 << 48),
                               ("lt_api_key_index", "Lighter API key 序号", 254)):
            if key in raw:
                value = raw.get(key)
                if value is None or str(value).strip() == "":
                    setattr(new, key, None)
                    continue
                try:
                    number = int(str(value).strip())
                except ValueError:
                    raise ConfigError(f"{label} 要填整数")
                if not (0 <= number <= hi):
                    raise ConfigError(f"{label} 要在 0 ~ {hi} 之间")
                setattr(new, key, number)
        if str(raw.get("lt_api_key") or "").strip():
            new.lt_api_key = _hex_key(raw["lt_api_key"], "Lighter API 私钥", range(32, 201))
        if new.hl_account and new.hl_api_key:
            from . import hl_sign
            try:
                agent = hl_sign.address_of(new.hl_api_key)
            except ValueError:
                raise ConfigError("Entropy API 钱包私钥不是合法私钥")
            if agent == new.hl_account:
                raise ConfigError("你填的是主钱包自己的私钥，这里不收（它能提币）。请到 app.hyperliquid.xyz/API "
                                  "生成并授权一个 API 钱包，填 API 钱包的私钥。")
        return new

    def public(self) -> Dict[str, Any]:
        """给面板看的：只有「填没填」，没有任何私钥。"""
        agent = ""
        if self.hl_api_key:
            try:
                from . import hl_sign
                agent = hl_sign.address_of(self.hl_api_key)
            except ValueError:
                agent = ""
        return {"hl_account": self.hl_account, "hl_key_set": bool(self.hl_api_key), "hl_api_wallet": agent,
                "lt_account_index": self.lt_account_index, "lt_api_key_index": self.lt_api_key_index,
                "lt_key_set": bool(self.lt_api_key), "complete": self.complete}

    def values(self) -> List[str]:
        """要从任何对外文字里抹掉的东西。"""
        return [v for v in (self.hl_api_key, self.lt_api_key) if v]

    def hl_config(self) -> HyperliquidConfig:
        return HyperliquidConfig(account_address=self.hl_account, api_private_key=self.hl_api_key)

    def lt_config(self, signer_lib: str) -> LighterConfig:
        return LighterConfig(account_index=self.lt_account_index, api_key_index=self.lt_api_key_index,
                             api_private_key=self.lt_api_key, signer_lib=signer_lib)

    @classmethod
    def load(cls, path: str) -> "Secrets":
        raw = load_json(path)
        try:
            return cls().merged(raw)
        except ConfigError:
            return cls()

    def save(self, path: str) -> None:
        save_json(path, asdict(self))


def redact(text: Any, secrets: Optional[Secrets]) -> str:
    out = str(text)
    for value in (secrets.values() if secrets else []):
        out = out.replace(value, "***").replace(value.upper(), "***")
    return out
