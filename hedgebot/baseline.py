"""正常基差：每个合约中间价基差的滚动中位数。

为什么要它：两家的同名合约经常有**长期存在的固定偏差**（指数源、资金费、休市时段不同）。拿固定偏差当价差去吃，
开仓吃到的那一点会在平仓时原样吐回去（纯亏手续费 + 两次穿价）。所以信号看的是「相对正常基差偏离了多少」，
平仓目标是「回到正常基差」，不是「回到 0」。口径同上游 arb-bot 的「回到正常水平净收益」。

和上游的差别：上游按时段攒 7 天的分钟线；这里是独立脚本，用最近一段时间（默认 30 分钟）的滚动窗口，
启动后攒够 baseline_min_sec（默认 5 分钟）才出信号，样本每分钟落盘一次、重启后接着用。
采样是**按时间**取的（每 2 秒取一次当前两边盘口的中间价），不是只在行情跳动时取——只在跳动时取会偏向价差被打歪的时刻。
"""
from __future__ import annotations

import json
import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple


@dataclass
class Normal:
    median: float      # bp
    p10: float
    p90: float
    mad: float         # 相对中位数的绝对偏差的中位数
    count: int
    span_sec: float


def _quantile(sorted_values: List[float], q: float) -> float:
    if not sorted_values:
        raise ValueError("空序列")
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def summarize(values: List[float], span_sec: float) -> Normal:
    ordered = sorted(values)
    median = _quantile(ordered, 0.5)
    deviations = sorted(abs(v - median) for v in ordered)
    return Normal(median=median, p10=_quantile(ordered, 0.10), p90=_quantile(ordered, 0.90),
                  mad=_quantile(deviations, 0.5), count=len(ordered), span_sec=span_sec)


class Baseline:
    MIN_SAMPLES = 30
    CACHE_SEC = 3.0

    def __init__(self, window_sec: float, min_sec: float, sample_sec: float = 2.0):
        self.window_sec = float(window_sec)
        self.min_sec = float(min_sec)
        self.sample_sec = float(sample_sec)
        self._rows: Dict[str, Deque[Tuple[float, float]]] = {}
        self._cache: Dict[str, Tuple[float, Optional[Normal]]] = {}

    def add(self, symbol: str, ts: float, basis_bp: float) -> None:
        rows = self._rows.get(symbol)
        if rows is None:
            rows = self._rows[symbol] = deque()
        if rows and ts <= rows[-1][0]:
            return  # 时间必须递增
        rows.append((ts, basis_bp))
        cutoff = ts - self.window_sec
        while rows and rows[0][0] < cutoff:
            rows.popleft()

    def normal(self, symbol: str, now: Optional[float] = None) -> Optional[Normal]:
        """样本没攒够返回 None（不出信号，不拿半截数据凑）。"""
        now = time.time() if now is None else now
        cached = self._cache.get(symbol)
        if cached and now - cached[0] < self.CACHE_SEC:
            return cached[1]
        rows = self._rows.get(symbol)
        result: Optional[Normal] = None
        if rows:
            cutoff = now - self.window_sec
            while rows and rows[0][0] < cutoff:
                rows.popleft()
            if len(rows) >= self.MIN_SAMPLES:
                span = rows[-1][0] - rows[0][0]
                # 最新一条也不能太旧（断线很久之后不能拿老样本当「现在的正常水平」）
                if span >= self.min_sec and now - rows[-1][0] <= max(60.0, self.sample_sec * 10):
                    result = summarize([b for _, b in rows], span)
        self._cache[symbol] = (now, result)
        return result

    def progress(self, symbol: str) -> Tuple[int, float]:
        rows = self._rows.get(symbol)
        if not rows:
            return 0, 0.0
        return len(rows), rows[-1][0] - rows[0][0]

    # ---- 落盘 ----
    def save(self, path: str) -> None:
        data = {"window_sec": self.window_sec, "saved_at": time.time(),
                "rows": {s: [[round(t, 2), round(b, 3)] for t, b in rows] for s, rows in self._rows.items()}}
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, path)

    def load(self, path: str, now: Optional[float] = None) -> int:
        """读回还在窗口里的样本；文件没有 / 读不懂 = 从零开始。返回读回的条数。"""
        now = time.time() if now is None else now
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded = 0
            for symbol, rows in (data.get("rows") or {}).items():
                keep: Deque[Tuple[float, float]] = deque()
                for t, b in rows:
                    t, b = float(t), float(b)
                    if now - self.window_sec <= t <= now and (not keep or t > keep[-1][0]):
                        keep.append((t, b))
                if keep:
                    self._rows[str(symbol)] = keep
                    loaded += len(keep)
            return loaded
        except (OSError, ValueError, TypeError, KeyError):
            return 0
