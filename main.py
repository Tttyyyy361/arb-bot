#!/usr/bin/env python3
"""Lighter（Robinhood Chain）↔ Entropy（Hyperliquid HIP-3 dex io）价差对冲机器人。

  python main.py run    -c config.yaml     跑（纸面还是实盘看 config.yaml 的 mode）
  python main.py pairs  -c config.yaml     列出两家同名的合约、手续费、最小下单额
  python main.py check  -c config.yaml     实盘前自检：只读，核对凭据 / 余额 / 持仓，不下单
  python main.py stats  -c config.yaml     统计 data/ 里攒的同步价差样本和已完成的周期
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import glob
import logging
import os
import signal
import statistics
import sys
from decimal import Decimal
from typing import Any, Dict, List, Tuple

import aiohttp

from hedgebot import __version__
from hedgebot import markets as M
from hedgebot.brokers import HL, LT, Broker, BrokerError, PaperBroker
from hedgebot.config import Config, ConfigError, load
from hedgebot.engine import Engine, us_session
from hedgebot.store import Store

log = logging.getLogger("hedgebot")


def setup_logging(level: str) -> None:
    logging.basicConfig(level=getattr(logging, level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%m-%d %H:%M:%S",
                        stream=sys.stdout)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def hl_base_taker(session: aiohttp.ClientSession, account: str) -> Decimal:
    """账户在 Hyperliquid 主 dex 的吃单费率（含档位 / 质押 / 推荐折扣）。没填地址或读不到就按基础档 0.045%。"""
    if not account:
        return M.HL_BASE_TAKER_FEE
    try:
        async with session.post(M.HL_INFO_URL, json={"type": "userFees", "user": account},
                                timeout=aiohttp.ClientTimeout(total=15)) as resp:
            fees = await resp.json(content_type=None)
        rate = Decimal(str(fees["userCrossRate"]))
        discount = Decimal(str(fees.get("activeReferralDiscount") or "0"))
        if Decimal(0) < rate <= Decimal("0.01") and Decimal(0) <= discount < 1:
            return rate * (1 - discount)
    except Exception as error:  # noqa: BLE001
        log.warning("读不到账户的 Hyperliquid 费率（%s），按基础档 0.045%% 算", type(error).__name__)
    return M.HL_BASE_TAKER_FEE


async def load_pairs(cfg: Config) -> Tuple[Dict[str, M.Pair], Dict[str, str]]:
    async with aiohttp.ClientSession() as session:
        base = await hl_base_taker(session, cfg.hyperliquid.account_address)
        hl = await M.fetch_hl_markets(session, cfg.hyperliquid.dexes, base, cfg.hyperliquid.entropy_self_rebate)
        lt = await M.fetch_lighter_markets(session)
    report = M.build_pairs(hl, lt, symbols=cfg.symbols, exclude=cfg.exclude_symbols, aliases=cfg.aliases,
                           max_identity_diff_pct=cfg.max_identity_diff_pct)
    return report.pairs, report.skipped


def print_pairs(cfg: Config, pairs: Dict[str, M.Pair], skipped: Dict[str, str]) -> None:
    print(f"两家同名、可交易的合约：{len(pairs)} 个（Entropy dex：{', '.join(d or 'main' for d in cfg.hyperliquid.dexes)}）")
    print(f"{'合约':<8}{'Entropy':<12}{'资产号':>8}{'最大杠杆':>6}{'逐仓':>5}{'单边费%':>9}  "
          f"{'Lighter id':>10}{'最大杠杆':>6}{'单边费%':>9}{'往返费bp':>9}{'数量步长':>9}{'最小下单$':>9}{'参考价':>11}")
    for symbol, pair in pairs.items():
        ref = pair.hl.mark_px or pair.lt.last_px or 0.0
        print(f"{symbol:<10}{pair.hl.coin:<13}{pair.hl.asset_id:>9}{pair.hl.max_leverage:>8}"
              f"{'是' if pair.hl.only_isolated else '否':>6}{float(pair.fee_hl) * 100:>10.4f}  "
              f"{pair.lt.market_id:>10}{pair.lt.max_leverage:>8}{float(pair.fee_lt) * 100:>10.4f}"
              f"{pair.fee_round_trip_bp:>10.2f}{str(pair.qty_step):>11}{pair.min_order_usd(ref):>10.1f}{ref:>12.6g}")
    for symbol, why in skipped.items():
        print(f"  跳过 {symbol}：{why}")
    low = [s for s, p in pairs.items()
           if (p.hl.mark_px or p.lt.last_px) and cfg.strategy.for_symbol(s, "order_usd", cfg.strategy.order_usd)
           < p.min_order_usd(p.hl.mark_px or p.lt.last_px or 0.0)]
    if low:
        print(f"  注意：strategy.order_usd 对这些合约不够最小下单额，不会出信号：{', '.join(low)}")


def build_brokers(cfg: Config, pairs: Dict[str, M.Pair], holder: Dict[str, Any]) -> Tuple[Broker, Broker]:
    if cfg.live:
        from hedgebot.hl_broker import HyperliquidBroker
        from hedgebot.lighter_broker import LighterBroker
        execution = cfg.execution
        return (HyperliquidBroker(cfg.hyperliquid, pairs, keepalive_sec=execution.keepalive_sec),
                LighterBroker(cfg.lighter, pairs, fill_timeout_sec=execution.fill_timeout_sec,
                              keepalive_sec=execution.keepalive_sec))

    def hl_book(pair: M.Pair):
        return holder["engine"].hl_feed.book(pair.hl.coin)

    def lt_book(pair: M.Pair):
        return holder["engine"].lt_feed.book(pair.lt.market_id)

    execution = cfg.execution
    return (PaperBroker(HL, hl_book, execution.paper_latency_hl_ms, lambda p: float(p.fee_hl)),
            PaperBroker(LT, lt_book, execution.paper_latency_lt_ms, lambda p: float(p.fee_lt)))


def apply_lighter_fee(pairs: Dict[str, M.Pair], lt_broker: Broker) -> None:
    """实盘：用账户自己的 Lighter 吃单费率（标准账户 = 0）代替市场表里的数。"""
    tick = getattr(lt_broker, "taker_fee_tick", None)
    if tick is None:
        return
    rate = Decimal(tick) / Decimal(1_000_000)
    for pair in pairs.values():
        pair.fee_lt = rate


async def cmd_run(cfg: Config) -> int:
    pairs, skipped = await load_pairs(cfg)
    print_pairs(cfg, pairs, skipped)
    if not pairs:
        log.error("没有可交易的同名合约，退出")
        return 2
    store = Store(cfg.data_dir)
    holder: Dict[str, Any] = {}
    hl_broker, lt_broker = build_brokers(cfg, pairs, holder)
    try:
        await asyncio.gather(hl_broker.start(), lt_broker.start())
    except BrokerError as error:
        log.error("实盘连接没通过，不启动：%s", error)
        await asyncio.gather(hl_broker.stop(), lt_broker.stop(), return_exceptions=True)
        return 2
    apply_lighter_fee(pairs, lt_broker)
    engine = Engine(cfg, pairs, hl_broker, lt_broker, store)
    holder["engine"] = engine
    panel = None
    try:
        await engine.startup_reconcile()
    except Exception as error:  # noqa: BLE001
        log.error("启动核对真实持仓失败，不启动（实盘不知道真实持仓不能跑）：%s: %s", type(error).__name__, error)
        await asyncio.gather(hl_broker.stop(), lt_broker.stop(), return_exceptions=True)
        return 2
    strategy = cfg.strategy
    log.info("=" * 78)
    log.info("模式：%s ｜ 单笔 %.0f 美元 × %dx ｜ 同时最多 %d 笔 ｜ 同步窗口 %.1fms（防假同步：%s）｜ 开仓：%s ｜ 单腿处理：%s",
             "【实盘】" if cfg.live else "纸面（不碰真实资金）", strategy.order_usd, strategy.leverage, strategy.max_open,
             strategy.sync_ms, "开" if strategy.lag_guard else "关",
             f"回到正常净收益 ≥ {strategy.entry.min_net_bp}bp" if strategy.entry.mode == "auto"
             else f"可成交价差 ≥ {strategy.entry.fixed_entry_bp}bp",
             cfg.execution.on_single_leg)
    log.info("平仓：整笔净利 ≥ %sbp%s%s ｜ 现在美股时段：%s", strategy.exit.take_profit_bp,
             f"；止损 {strategy.exit.stop_loss_bp}bp" if strategy.exit.stop_loss_bp else "",
             f"；超时 {strategy.exit.max_hold_sec:.0f}s" if strategy.exit.max_hold_sec else "", us_session(__import__("time").time()))
    log.info("=" * 78)
    if cfg.web.enabled:
        from hedgebot.web import WebPanel
        panel = WebPanel(cfg.web, engine)
        try:
            await panel.start()
        except OSError as error:
            log.error("面板起不来（端口 %d 被占？）：%s —— 机器人照常跑", cfg.web.port, error)
            panel = None

    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopping.set)
        except NotImplementedError:
            pass
    runner = asyncio.create_task(engine.run())
    waiter = asyncio.create_task(stopping.wait())
    done, _ = await asyncio.wait({runner, waiter}, return_when=asyncio.FIRST_COMPLETED)
    code = 0
    if runner in done and runner.exception() is not None:
        log.error("引擎异常退出：%r", runner.exception())
        code = 1
    log.info("正在停止：不再开新仓，等在途的单子有结果（已有的对冲仓位不会自动平，下次启动接着管）")
    await engine.stop()
    waiter.cancel()
    if not runner.done():
        runner.cancel()
    await asyncio.gather(runner, waiter, return_exceptions=True)
    if panel:
        await panel.stop()
    await asyncio.gather(hl_broker.stop(), lt_broker.stop(), return_exceptions=True)
    store.close()
    open_positions = [s for s, sym in engine.syms.items() if sym.position is not None]
    if open_positions:
        log.warning("停止时还有对冲仓位没平：%s（%s）", ", ".join(open_positions),
                    "留在交易所上，下次启动接管" if cfg.live else "纸面仓位记在 data/state.json，下次启动接着管")
    return code


async def cmd_pairs(cfg: Config) -> int:
    pairs, skipped = await load_pairs(cfg)
    print_pairs(cfg, pairs, skipped)
    return 0


async def cmd_check(cfg: Config) -> int:
    """实盘前自检（只读，不下单、不改杠杆）。"""
    from hedgebot.config import from_dict
    import yaml
    with open(cfg.path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    raw["mode"] = "live"
    try:
        live_cfg = from_dict(raw, path=cfg.path)
    except ConfigError as error:
        print(f"✗ 配置：{error}")
        return 2
    pairs, skipped = await load_pairs(live_cfg)
    print_pairs(live_cfg, pairs, skipped)
    if not pairs:
        print("✗ 没有可交易的同名合约")
        return 2
    hl_broker, lt_broker = build_brokers(live_cfg, pairs, {})
    failed = False
    for name, broker in (("Entropy（Hyperliquid）", hl_broker), ("Lighter（Robinhood Chain）", lt_broker)):
        try:
            await broker.start()
            print(f"✓ {name} 凭据通过：{broker.health()}")
            balance = await broker.balance()
            print(f"  余额：{balance}")
            positions = await broker.positions()
            if positions:
                for symbol, position in positions.items():
                    print(f"  持仓 {symbol}: {'多' if position.qty > 0 else '空'} {abs(position.qty)} @{position.entry_px}")
            else:
                print("  配对里的合约上没有持仓")
        except BrokerError as error:
            failed = True
            print(f"✗ {name}：{error}")
        except Exception as error:  # noqa: BLE001
            failed = True
            print(f"✗ {name}：{type(error).__name__}: {error}")
    await asyncio.gather(hl_broker.stop(), lt_broker.stop(), return_exceptions=True)
    need = live_cfg.strategy.order_usd / live_cfg.strategy.leverage
    print(f"每笔每家大约占用保证金 {need:.1f} 美元（{live_cfg.strategy.order_usd:.0f} ÷ {live_cfg.strategy.leverage}x），"
          f"同时最多 {live_cfg.strategy.max_open} 笔 → 每家至少备 {need * live_cfg.strategy.max_open * 1.5:.0f} 美元。")
    print("自检" + ("没通过：按上面 ✗ 的提示改 config.yaml" if failed else "通过。把 config.yaml 的 mode 改成 live 再 run 就是实盘。"))
    return 2 if failed else 0


def _pct(values: List[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))]


def cmd_stats(cfg: Config) -> int:
    directory = os.path.abspath(os.path.expanduser(cfg.data_dir))
    files = sorted(glob.glob(os.path.join(directory, "samples-*.csv")))
    by_symbol: Dict[str, Dict[str, List[float]]] = {}
    rows = 0
    for path in files:
        with open(path, "r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                rows += 1
                bucket = by_symbol.setdefault(row["symbol"], {"basis": [], "e_lt": [], "e_hl": [], "n_lt": [],
                                                              "n_hl": [], "lag": [], "skew": []})
                for key, column in (("basis", "basis_bp"), ("e_lt", "entry_long_lt_bp"), ("e_hl", "entry_long_hl_bp"),
                                    ("n_lt", "net_normal_long_lt_bp"), ("n_hl", "net_normal_long_hl_bp"),
                                    ("lag", "hl_lag_ms"), ("skew", "skew_ms")):
                    value = row.get(column)
                    if value not in (None, ""):
                        try:
                            bucket[key].append(float(value))
                        except ValueError:
                            pass
    print(f"同步价差样本：{rows} 行，{len(files)} 个文件（{directory}）")
    if by_symbol:
        print(f"{'合约':<8}{'样本':>7}{'基差均值':>9}{'基差σ':>8}{'基差P5':>8}{'基差P95':>8}"
              f"{'多L价差P95':>10}{'多E价差P95':>10}{'回正常净>0占比':>13}{'Entropy延迟P50':>14}")
        for symbol, b in sorted(by_symbol.items()):
            if len(b["basis"]) < 2:
                continue
            nets = [max(x, y) for x, y in zip(b["n_lt"], b["n_hl"])] if b["n_lt"] and len(b["n_lt"]) == len(b["n_hl"]) else []
            positive = f"{sum(1 for v in nets if v > 0) / len(nets) * 100:.1f}%" if nets else "–"
            print(f"{symbol:<10}{len(b['basis']):>7}{statistics.fmean(b['basis']):>11.2f}{statistics.pstdev(b['basis']):>9.2f}"
                  f"{_pct(b['basis'], 0.05):>9.2f}{_pct(b['basis'], 0.95):>9.2f}"
                  f"{(_pct(b['e_lt'], 0.95) if b['e_lt'] else float('nan')):>12.2f}"
                  f"{(_pct(b['e_hl'], 0.95) if b['e_hl'] else float('nan')):>12.2f}{positive:>14}"
                  f"{(statistics.median(b['lag']) if b['lag'] else float('nan')):>15.0f}")
    trades = Store(cfg.data_dir).read_trades()
    good = [t for t in trades if t.get("net_usd") not in (None, "") and "不可信" not in (t.get("note") or "")]
    print(f"\n已完成周期：{len(good)} 笔" + (f"（另有 {len(trades) - len(good)} 笔盈亏不可信的没算）" if len(trades) != len(good) else ""))
    if good:
        net = [float(t["net_usd"]) for t in good]
        gross = sum(float(t["gross_usd"] or 0) for t in good)
        fee = sum(float(t["fee_usd"] or 0) for t in good)
        slips = [float(t["open_slip_bp"]) for t in good if t.get("open_slip_bp") not in (None, "")]
        holds = [float(t["hold_sec"]) for t in good if t.get("hold_sec") not in (None, "")]
        volume = sum(float(t["notional_usd"] or 0) for t in good) * 2
        print(f"  净利合计 {sum(net):+.4f} 美元 = 价差盈亏 {gross:+.4f} − 手续费 {fee:.4f}；胜率 {sum(1 for v in net if v > 0) / len(net) * 100:.0f}%")
        print(f"  每家成交额约 {volume:.0f} 美元（开 + 平）；每笔净利中位数 {statistics.median(net):+.4f} 美元")
        if slips:
            print(f"  开仓损耗（发现价差 − 实际成交价差）：中位数 {statistics.median(slips):.2f}bp，P90 {_pct(slips, 0.9):.2f}bp")
        if holds:
            print(f"  持有时间：中位数 {statistics.median(holds):.0f} 秒，最长 {max(holds):.0f} 秒")
        by_reason: Dict[str, List[float]] = {}
        for t in good:
            by_reason.setdefault(t.get("close_reason") or "?", []).append(float(t["net_usd"]))
        for reason, values in sorted(by_reason.items()):
            print(f"  {reason}: {len(values)} 笔，净 {sum(values):+.4f} 美元")
        modes = {t.get("mode") for t in good}
        if "paper" in modes:
            print("  注意：里面有纸面周期。纸面是拿真实盘口 + 模拟延迟撮合的，不等于实盘成交。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="run", choices=["run", "pairs", "check", "stats"])
    parser.add_argument("-c", "--config", default="config.yaml")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args()
    if not os.path.exists(args.config):
        print(f"找不到配置文件 {args.config}。先 `cp config.example.yaml config.yaml` 再改。")
        return 2
    try:
        cfg = load(args.config)
    except ConfigError as error:
        # check 命令要在纸面配置上也能跑：凭据没填全的报错留给 check 自己说
        if args.command != "check":
            print(f"配置有问题：{error}")
            return 2
        import yaml
        from hedgebot.config import from_dict
        with open(args.config, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        raw["mode"] = "paper"
        try:
            cfg = from_dict(raw, path=os.path.abspath(args.config))
        except ConfigError as inner:
            print(f"配置有问题：{inner}")
            return 2
    setup_logging(cfg.log_level)
    if args.command == "stats":
        return cmd_stats(cfg)
    handler = {"run": cmd_run, "pairs": cmd_pairs, "check": cmd_check}[args.command]
    try:
        return asyncio.run(handler(cfg))
    except KeyboardInterrupt:
        return 130
    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as error:
        print(f"启动失败：{type(error).__name__}: {error}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
