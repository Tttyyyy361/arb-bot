"""配置：config.yaml -> dataclass，带范围校验。实盘凭据只从 config.yaml / 环境变量读，不打印、不落盘。

环境变量可以覆盖凭据（方便不把密钥写进文件）：
  HEDGE_HL_ACCOUNT_ADDRESS / HEDGE_HL_API_PRIVATE_KEY
  HEDGE_LIGHTER_ACCOUNT_INDEX / HEDGE_LIGHTER_API_KEY_INDEX / HEDGE_LIGHTER_API_PRIVATE_KEY
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional

import yaml

SESSIONS = ("rth", "pre", "post", "overnight", "weekend")


class ConfigError(ValueError):
    pass


def _num(section: Dict[str, Any], key: str, default: float, lo: float, hi: float, where: str) -> float:
    raw = section.get(key, default)
    if raw is None:
        raw = default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}.{key} 必须是数字，收到 {raw!r}")
    if not (lo <= value <= hi):
        raise ConfigError(f"{where}.{key} 必须在 {lo} ~ {hi} 之间，收到 {value}")
    return value


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _quoted(value: Any, where: str) -> str:
    """地址 / 私钥必须是字符串。YAML 会把没加引号的 0x… 读成整数（前导 0 也丢了），还原不回去：直接报错让人加引号。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        raise ConfigError(f"{where} 被 YAML 读成了数字：请给它加上引号，例如 {where.split('.')[-1]}: \"0x…\"")
    return _text(value)


@dataclass
class HyperliquidConfig:
    dexes: List[str] = field(default_factory=lambda: ["io"])
    account_address: str = ""
    api_private_key: str = ""
    entropy_self_rebate: Decimal = Decimal("0")
    margin_mode: str = "isolated"          # isolated | cross（io 大多数合约只允许逐仓）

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
    margin_mode: str = "cross"             # cross | isolated

    @property
    def complete(self) -> bool:
        # 注意：account_index / api_key_index 可以是 0，不能用「真值」判断。
        return self.account_index is not None and self.api_key_index is not None and bool(self.api_private_key)


@dataclass
class EntryConfig:
    mode: str = "auto"                 # auto = 相对滚动基准；fixed = 固定阈值
    min_net_bp: float = 1.0            # auto：回到正常基差后的预估净利门槛（bp）
    fixed_entry_bp: float = 8.0        # fixed：开仓可成交价差门槛（bp）
    require_positive_spread: bool = True
    require_positive_net_to_zero: bool = False   # 上游的更严口径：收敛到 0 也得为正（默认关，开了信号会少很多）
    hold_ms: float = 0.0
    baseline_window_sec: float = 1800.0
    baseline_min_sec: float = 300.0
    max_entry_bp: float = 80.0         # 价差大得离谱（多半是一边盘口冻住 / 熔断）不开


@dataclass
class ExitConfig:
    take_profit_bp: float = 0.5        # 按实际成交价、扣完往返手续费的整笔净利 >= 它就平
    stop_loss_bp: float = 0.0          # 0 = 关
    max_hold_sec: float = 0.0          # 0 = 不限
    timeout_max_loss_bp: float = 0.0   # 超时之后，亏损不超过它才平（要「到点无条件平」就填 9999）


@dataclass
class StrategyConfig:
    order_usd: float = 50.0
    leverage: int = 3
    max_open: int = 3
    sync_ms: float = 5.0
    lag_guard: bool = True             # 防假同步：信号在「按交易所时间戳对齐」的口径上也成立才下单
    cooldown_sec: float = 5.0
    max_daily_loss_usd: float = 20.0
    max_consecutive_failures: int = 3
    trade_sessions: List[str] = field(default_factory=lambda: list(SESSIONS))
    entry: EntryConfig = field(default_factory=EntryConfig)
    exit: ExitConfig = field(default_factory=ExitConfig)
    overrides: Dict[str, Dict[str, float]] = field(default_factory=dict)   # 逐合约覆盖：{NVDA: {min_net_bp: 2}}

    def for_symbol(self, symbol: str, key: str, default: float) -> float:
        value = self.overrides.get(symbol, {}).get(key)
        return float(value) if value is not None else default


@dataclass
class ExecutionConfig:
    ioc_slippage_bp: float = 20.0
    retry_missing_leg: int = 2
    retry_delay_sec: float = 0.3
    on_single_leg: str = "hold"        # hold = 锁住这个合约、报出真实持仓等人处理（默认）；unwind = 把多出来的那条腿只减仓平掉
    fill_timeout_sec: float = 6.0
    dust_usd: float = 11.0             # 两腿数量差折成美元不到这个数，当成对冲好了（交易所最小下单额约 10 美元，补不了）
    lock_after_single_leg_sec: float = 900.0
    paper_latency_hl_ms: float = 250.0
    paper_latency_lt_ms: float = 350.0
    set_leverage: bool = True
    keepalive_sec: float = 20.0


@dataclass
class WebConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8910
    token: str = ""


@dataclass
class Config:
    mode: str = "paper"                # paper | live
    symbols: List[str] = field(default_factory=list)
    exclude_symbols: List[str] = field(default_factory=list)
    aliases: Dict[str, str] = field(default_factory=dict)
    max_identity_diff_pct: float = 1.5
    data_dir: str = "./data"
    record_samples: bool = True
    sample_interval_sec: float = 5.0
    log_level: str = "INFO"
    hyperliquid: HyperliquidConfig = field(default_factory=HyperliquidConfig)
    lighter: LighterConfig = field(default_factory=LighterConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    web: WebConfig = field(default_factory=WebConfig)
    path: str = ""

    @property
    def live(self) -> bool:
        return self.mode == "live"


def _strategy(raw: Dict[str, Any]) -> StrategyConfig:
    entry_raw = raw.get("entry") or {}
    exit_raw = raw.get("exit") or {}
    mode = str(entry_raw.get("mode", "auto")).lower()
    if mode not in ("auto", "fixed"):
        raise ConfigError("strategy.entry.mode 只能是 auto 或 fixed")
    entry = EntryConfig(
        mode=mode,
        min_net_bp=_num(entry_raw, "min_net_bp", 1.0, -50, 500, "strategy.entry"),
        fixed_entry_bp=_num(entry_raw, "fixed_entry_bp", 8.0, -100, 1000, "strategy.entry"),
        require_positive_spread=bool(entry_raw.get("require_positive_spread", True)),
        require_positive_net_to_zero=bool(entry_raw.get("require_positive_net_to_zero", False)),
        hold_ms=_num(entry_raw, "hold_ms", 0.0, 0, 600_000, "strategy.entry"),
        baseline_window_sec=_num(entry_raw, "baseline_window_sec", 1800, 30, 7 * 86400, "strategy.entry"),
        baseline_min_sec=_num(entry_raw, "baseline_min_sec", 300, 5, 86400, "strategy.entry"),
        max_entry_bp=_num(entry_raw, "max_entry_bp", 80, 1, 5000, "strategy.entry"),
    )
    if entry.baseline_min_sec > entry.baseline_window_sec:
        raise ConfigError("strategy.entry.baseline_min_sec 不能大于 baseline_window_sec")
    exit_ = ExitConfig(
        take_profit_bp=_num(exit_raw, "take_profit_bp", 0.5, -100, 1000, "strategy.exit"),
        stop_loss_bp=_num(exit_raw, "stop_loss_bp", 0.0, 0, 5000, "strategy.exit"),
        max_hold_sec=_num(exit_raw, "max_hold_sec", 0.0, 0, 30 * 86400, "strategy.exit"),
        timeout_max_loss_bp=_num(exit_raw, "timeout_max_loss_bp", 0.0, 0, 10000, "strategy.exit"),
    )
    sessions = [str(s).lower() for s in (raw.get("trade_sessions") or SESSIONS)]
    for s in sessions:
        if s not in SESSIONS:
            raise ConfigError(f"strategy.trade_sessions 里的 {s!r} 不认识（可选：{', '.join(SESSIONS)}）")
    overrides: Dict[str, Dict[str, float]] = {}
    for symbol, values in (raw.get("overrides") or {}).items():
        if not isinstance(values, dict):
            raise ConfigError(f"strategy.overrides.{symbol} 要写成 {{键: 数字}}")
        allowed = {"min_net_bp", "fixed_entry_bp", "take_profit_bp", "order_usd"}
        for key, value in values.items():
            if key not in allowed:
                raise ConfigError(f"strategy.overrides.{symbol}.{key} 不支持（可选：{sorted(allowed)}）")
            try:
                float(value)
            except (TypeError, ValueError):
                raise ConfigError(f"strategy.overrides.{symbol}.{key} 必须是数字")
        overrides[str(symbol).upper()] = {k: float(v) for k, v in values.items()}
    leverage = _num(raw, "leverage", 3, 1, 50, "strategy")
    if leverage != int(leverage):
        raise ConfigError("strategy.leverage 必须是整数")
    return StrategyConfig(
        order_usd=_num(raw, "order_usd", 50, 11, 1_000_000, "strategy"),
        leverage=int(leverage),
        max_open=int(_num(raw, "max_open", 3, 1, 100, "strategy")),
        sync_ms=_num(raw, "sync_ms", 5, 0.1, 600_000, "strategy"),
        lag_guard=bool(raw.get("lag_guard", True)),
        cooldown_sec=_num(raw, "cooldown_sec", 5, 0, 86400, "strategy"),
        max_daily_loss_usd=_num(raw, "max_daily_loss_usd", 20, 0, 1_000_000, "strategy"),
        max_consecutive_failures=int(_num(raw, "max_consecutive_failures", 3, 1, 100, "strategy")),
        trade_sessions=sessions, entry=entry, exit=exit_, overrides=overrides,
    )


def _execution(raw: Dict[str, Any]) -> ExecutionConfig:
    policy = str(raw.get("on_single_leg", "hold")).lower()
    if policy not in ("unwind", "hold"):
        raise ConfigError("execution.on_single_leg 只能是 hold 或 unwind")
    return ExecutionConfig(
        ioc_slippage_bp=_num(raw, "ioc_slippage_bp", 20, 0.5, 500, "execution"),
        retry_missing_leg=int(_num(raw, "retry_missing_leg", 2, 0, 10, "execution")),
        retry_delay_sec=_num(raw, "retry_delay_sec", 0.3, 0, 10, "execution"),
        on_single_leg=policy,
        fill_timeout_sec=_num(raw, "fill_timeout_sec", 6, 1, 60, "execution"),
        dust_usd=_num(raw, "dust_usd", 11, 0, 1000, "execution"),
        lock_after_single_leg_sec=_num(raw, "lock_after_single_leg_sec", 900, 0, 7 * 86400, "execution"),
        paper_latency_hl_ms=_num(raw, "paper_latency_hl_ms", 250, 0, 10000, "execution"),
        paper_latency_lt_ms=_num(raw, "paper_latency_lt_ms", 350, 0, 10000, "execution"),
        set_leverage=bool(raw.get("set_leverage", True)),
        keepalive_sec=_num(raw, "keepalive_sec", 20, 0, 600, "execution"),
    )


def _int_or_none(value: Any, where: str) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{where} 必须是整数，收到 {value!r}")


def from_dict(raw: Dict[str, Any], path: str = "") -> Config:
    raw = raw or {}
    mode = str(raw.get("mode", "paper")).lower()
    if mode not in ("paper", "live"):
        raise ConfigError("mode 只能是 paper 或 live")

    hl_raw = raw.get("hyperliquid") or {}
    dexes = hl_raw.get("dexes") or ["io"]
    if isinstance(dexes, str):
        dexes = [d.strip() for d in dexes.split(",") if d.strip()]
    dexes = ["" if str(d).lower() in ("", "main") else str(d).lower() for d in dexes]
    margin_hl = str(hl_raw.get("margin_mode", "isolated")).lower()
    if margin_hl not in ("isolated", "cross"):
        raise ConfigError("hyperliquid.margin_mode 只能是 isolated 或 cross")
    rebate = Decimal(str(hl_raw.get("entropy_self_rebate", 0) or 0))
    if not (Decimal(0) <= rebate <= Decimal(2)):
        raise ConfigError("hyperliquid.entropy_self_rebate 必须在 0 ~ 2 之间（0.6 = 60%，2 = 200%）")
    address = os.environ.get("HEDGE_HL_ACCOUNT_ADDRESS") or _quoted(hl_raw.get("account_address"),
                                                                    "hyperliquid.account_address")
    if address and not (address.startswith("0x") and len(address) == 42):
        raise ConfigError("hyperliquid.account_address 要是 0x 开头的 42 位地址（YAML 里记得加引号）")
    hl = HyperliquidConfig(
        dexes=dexes, account_address=address.lower(),
        api_private_key=os.environ.get("HEDGE_HL_API_PRIVATE_KEY") or _quoted(hl_raw.get("api_private_key"),
                                                                              "hyperliquid.api_private_key"),
        entropy_self_rebate=rebate, margin_mode=margin_hl,
    )

    lt_raw = raw.get("lighter") or {}
    margin_lt = str(lt_raw.get("margin_mode", "cross")).lower()
    if margin_lt not in ("isolated", "cross"):
        raise ConfigError("lighter.margin_mode 只能是 isolated 或 cross")
    lt = LighterConfig(
        account_index=_int_or_none(os.environ.get("HEDGE_LIGHTER_ACCOUNT_INDEX") or lt_raw.get("account_index"),
                                   "lighter.account_index"),
        api_key_index=_int_or_none(os.environ.get("HEDGE_LIGHTER_API_KEY_INDEX") or lt_raw.get("api_key_index"),
                                   "lighter.api_key_index"),
        api_private_key=os.environ.get("HEDGE_LIGHTER_API_PRIVATE_KEY") or _quoted(lt_raw.get("api_private_key"),
                                                                                   "lighter.api_private_key"),
        signer_lib=str(lt_raw.get("signer_lib") or "./lib/lighter-signer-linux-amd64.so"),
        signer_sha256=_text(lt_raw.get("signer_sha256")).lower(),
        margin_mode=margin_lt,
    )
    if lt.api_key_index is not None and not (0 <= lt.api_key_index <= 254):
        raise ConfigError("lighter.api_key_index 必须是 0 ~ 254")

    web_raw = raw.get("web") or {}
    web = WebConfig(enabled=bool(web_raw.get("enabled", True)), host=str(web_raw.get("host", "127.0.0.1")),
                    port=int(_num(web_raw, "port", 8910, 1, 65535, "web")), token=_text(web_raw.get("token")))

    aliases = {str(k).upper(): str(v).upper() for k, v in (raw.get("aliases") or {}).items()}
    cfg = Config(
        mode=mode,
        symbols=[str(s).upper() for s in (raw.get("symbols") or [])],
        exclude_symbols=[str(s).upper() for s in (raw.get("exclude_symbols") or [])],
        aliases=aliases,
        max_identity_diff_pct=_num(raw, "max_identity_diff_pct", 1.5, 0.05, 50, "config"),
        data_dir=str(raw.get("data_dir") or "./data"),
        record_samples=bool(raw.get("record_samples", True)),
        sample_interval_sec=_num(raw, "sample_interval_sec", 5, 0.2, 3600, "config"),
        log_level=str(raw.get("log_level", "INFO")).upper(),
        hyperliquid=hl, lighter=lt,
        strategy=_strategy(raw.get("strategy") or {}),
        execution=_execution(raw.get("execution") or {}),
        web=web, path=path,
    )
    if cfg.live:
        missing = []
        if not hl.complete:
            missing.append("hyperliquid.account_address / api_private_key")
        if not lt.complete:
            missing.append("lighter.account_index / api_key_index / api_private_key")
        if missing:
            raise ConfigError("mode=live 但凭据没填全：" + "；".join(missing))
    return cfg


def load(path: str) -> Config:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    if not isinstance(raw, dict):
        raise ConfigError("config.yaml 顶层必须是键值结构")
    return from_dict(raw, path=os.path.abspath(path))
