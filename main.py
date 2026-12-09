#!/usr/bin/env python3
"""Lighter（Robinhood Chain）↔ Entropy 价差对冲机器人。所有设置都在网页面板上做。

  python main.py serve  [--host 127.0.0.1] [--port 8910]    启动（面板 + 机器人）；一般由 ./install.sh 装成服务
  python main.py passwd [--generate]                         设置 / 重置面板密码
  python main.py pairs                                       列出两家同名的合约
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import secrets
import signal
import ssl
import sys
import time
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(level=getattr(logging, level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%m-%d %H:%M:%S",
                        stream=sys.stdout)
    # 日志时间用北京时间（和面板、trades.csv 一致），不管服务器设的是什么时区
    logging.Formatter.converter = lambda *args: time.gmtime(time.time() + 8 * 3600)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


def cmd_passwd(args: argparse.Namespace) -> int:
    from hedgebot.config import ConfigError
    from hedgebot.store import Store
    from hedgebot.web import Auth
    auth = Auth(Store(args.data).path("auth.json"))
    if args.generate:
        password = secrets.token_urlsafe(15)
    else:
        password = getpass.getpass("新的面板密码（至少 8 位）：")
        if password != getpass.getpass("再输一遍："):
            print("两次不一样，没有改。")
            return 2
    try:
        auth.set_password(password)
    except ConfigError as error:
        print(f"没有改：{error}")
        return 2
    if args.generate:
        print(f"面板密码：{password}")
        print("只显示这一次，记下来。忘了就再运行一次这条命令重新生成。")
    else:
        print("面板密码已设置。")
    return 0


async def cmd_pairs(args: argparse.Namespace) -> int:
    import aiohttp
    from hedgebot import markets as M
    async with aiohttp.ClientSession() as session:
        hl = await M.fetch_hl_markets(session, ["io"], M.HL_BASE_TAKER_FEE, Decimal(0))
        lt = await M.fetch_lighter_markets(session)
    report = M.build_pairs(hl, lt, symbols=[], exclude=[], aliases={}, max_identity_diff_pct=1.5)
    print(f"两家同名、可交易的合约：{len(report.pairs)} 个")
    print(f"{'合约':<8}{'Entropy':<12}{'最大杠杆':>6}{'单边费%':>9}  {'Lighter id':>10}{'最大杠杆':>6}{'单边费%':>9}"
          f"{'往返费bp':>9}{'数量步长':>9}{'最小单笔$':>9}{'参考价':>11}")
    for symbol, pair in report.pairs.items():
        ref = pair.hl.mark_px or pair.lt.last_px or 0.0
        print(f"{symbol:<10}{pair.hl.coin:<13}{pair.hl.max_leverage:>8}{float(pair.fee_hl) * 100:>10.4f}  "
              f"{pair.lt.market_id:>10}{pair.lt.max_leverage:>8}{float(pair.fee_lt) * 100:>10.4f}"
              f"{pair.fee_round_trip_bp:>10.2f}{str(pair.qty_step):>11}{pair.min_order_usd(ref):>10.1f}{ref:>12.6g}")
    for symbol, why in report.skipped.items():
        print(f"  跳过 {symbol}：{why}")
    return 0


async def cmd_serve(args: argparse.Namespace) -> int:
    from hedgebot import __version__
    from hedgebot.app import App
    from hedgebot.web import LOCAL_HOSTS, Auth, WebPanel
    log = logging.getLogger("hedgebot")
    core = App(args.data, args.signer)
    auth = Auth(core.store.path("auth.json"))
    if not auth.configured:
        print("还没设置面板密码。先运行：python main.py passwd --generate")
        return 2
    cert = args.cert or core.store.path(os.path.join("tls", "cert.pem"))
    key = args.key or core.store.path(os.path.join("tls", "key.pem"))
    context = None
    if not args.no_tls and os.path.exists(cert) and os.path.exists(key):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
    if context is None and args.host not in LOCAL_HOSTS:
        why = "用了 --no-tls" if args.no_tls else f"没有 TLS 证书（{cert}）"
        print(f"拒绝启动：要监听 {args.host}（外网能访问），但{why}。\n"
              "面板密码和私钥都是在面板上填的，明文 HTTP 走公网会被看到。重新运行 ./install.sh 生成证书，"
              "或者用 --host 127.0.0.1 配合 SSH 隧道。")
        return 2
    panel = WebPanel(core, auth, args.host, args.port, context)
    log.info("版本 %s ｜ 数据目录 %s ｜ 模式 %s", __version__, core.store.dir, core.settings.mode)
    try:
        await panel.start()
    except OSError as error:
        print(f"面板起不来（端口 {args.port} 被占？）：{error}")
        return 2
    await core.start()
    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopping.set)
        except NotImplementedError:
            pass
    await stopping.wait()
    log.info("正在停止：不再发新单，等在途的单子有结果（已有的对冲仓位不会自动平，下次启动接着管）")
    await panel.stop()
    await core.shutdown()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "passwd", "pairs"])
    parser.add_argument("--data", default=os.path.join(HERE, "data"), help="数据目录（设置、凭据、记录）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8910)
    parser.add_argument("--cert", default="", help="TLS 证书（默认 data/tls/cert.pem）")
    parser.add_argument("--key", default="", help="TLS 私钥（默认 data/tls/key.pem）")
    parser.add_argument("--no-tls", action="store_true", help="不用 HTTPS（只允许监听本机，配合 SSH 隧道）")
    parser.add_argument("--signer", default=os.path.join(HERE, "lib", "lighter-signer-linux-amd64.so"))
    parser.add_argument("--generate", action="store_true", help="passwd：随机生成一个密码并打印")
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "passwd":
        return cmd_passwd(args)
    setup_logging()
    try:
        return asyncio.run(cmd_pairs(args) if args.command == "pairs" else cmd_serve(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
