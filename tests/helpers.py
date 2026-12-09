"""测试公用：造一对合约、造盘口。"""
from __future__ import annotations

import os
import sys
import time
from decimal import Decimal
from typing import List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import logging  # noqa: E402

logging.disable(logging.CRITICAL)      # 测试里故意制造单腿 / 异常，日志不用刷屏

from hedgebot.book import LocalBook  # noqa: E402
from hedgebot.markets import HlMarket, LtMarket, Pair  # noqa: E402


def make_pair(symbol: str = "NVDA", fee_hl: str = "0.00009", fee_lt: str = "0", sz_decimals: int = 3,
              lt_size_decimals: int = 4, lt_price_decimals: int = 2, market_id: int = 15) -> Pair:
    hl = HlMarket(dex="io", coin=f"io:{symbol}", base=symbol, asset_id=200014, sz_decimals=sz_decimals,
                  max_leverage=25, only_isolated=True, growth=True, fee_scale=Decimal(1),
                  taker_fee=Decimal(fee_hl), mark_px=129.0)
    lt = LtMarket(market_id=market_id, symbol=symbol, size_decimals=lt_size_decimals,
                  price_decimals=lt_price_decimals, supported_size_decimals=lt_size_decimals,
                  supported_price_decimals=lt_price_decimals, min_base=Decimal("0.04"), min_quote=Decimal("10"),
                  min_imf=500, taker_fee=Decimal(fee_lt), last_px=129.0)
    step = max(Decimal(1).scaleb(-sz_decimals), Decimal(1).scaleb(-lt_size_decimals))
    return Pair(symbol=symbol, hl=hl, lt=lt, qty_step=step, fee_hl=Decimal(fee_hl), fee_lt=Decimal(fee_lt))


def book(bids: List[Tuple[float, float]], asks: List[Tuple[float, float]], recv_ns: Optional[int] = None,
         source_ms: Optional[int] = None) -> LocalBook:
    b = LocalBook()
    b.replace(bids, asks)
    b.recv_ns = time.monotonic_ns() if recv_ns is None else recv_ns
    b.source_ms = source_ms
    return b
