"""落盘：状态、事件、成交周期、价差样本。全部在 data_dir 下，纯文本，方便事后统计。

  state-paper.json / state-live.json   当前持有的每一单、是否异常停机、累计盈亏（原子替换、0600）
  events.jsonl          每一次下单、每条腿的结局、异常的完整记录（只追加）
  trades.csv            每平掉一单一行：发现价差、实际成交价差、四条腿成交价、手续费、净利
  samples-YYYYMMDD.csv  同步价差样本（两边行情到达时间差 <= sync_ms 的那些），按 5 秒节流
"""
from __future__ import annotations

import csv
import json
import os
import time
from typing import Any, Dict, List, Optional

from .config import load_json, save_json

TRADE_COLUMNS = [
    "id", "mode", "symbol", "direction", "opened_at", "closed_at", "hold_sec",
    "qty_hl", "qty_lt", "notional_usd",
    "signal_entry_bp", "fill_entry_bp", "open_slip_bp", "normal_bp", "net_normal_bp_at_open",
    "hl_open_px", "lt_open_px", "hl_close_px", "lt_close_px",
    "signal_close_net_bp", "gross_usd", "fee_usd", "net_usd", "net_bp", "fee_estimated",
    "close_reason", "open_skew_ms", "open_fire_ms", "open_hl_ms", "open_lt_ms", "close_hl_ms", "close_lt_ms", "note",
    # 每条腿各丢了多少（成交价比信号那一刻看到的价差多少 bp，正数 = 更差）
    "open_hl_slip_bp", "open_lt_slip_bp", "close_hl_slip_bp", "close_lt_slip_bp",
]

SAMPLE_COLUMNS = [
    "ts_ms", "symbol", "skew_ms", "hl_bid", "hl_ask", "lt_bid", "lt_ask", "hl_bid_sz", "hl_ask_sz",
    "qty", "basis_bp", "entry_long_lt_bp", "entry_long_hl_bp", "exit_cross_bp", "fees_bp",
    "normal_bp", "net_normal_long_lt_bp", "net_normal_long_hl_bp", "hl_lag_ms", "lt_lag_ms",
]


def _day(ts: float) -> str:
    return time.strftime("%Y%m%d", time.gmtime(ts))


class Store:
    def __init__(self, data_dir: str):
        self.dir = os.path.abspath(os.path.expanduser(data_dir))
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.events_path = os.path.join(self.dir, "events.jsonl")
        self.trades_path = os.path.join(self.dir, "trades.csv")
        self._events = open(self.events_path, "a", encoding="utf-8", buffering=1)
        self._upgrade_trades()
        self._sample_day = ""
        self._sample_file = None
        self._sample_writer = None

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    # ---- 状态 ----
    def load_state(self, name: str = "state.json") -> Dict[str, Any]:
        return load_json(self.path(name))

    def save_state(self, state: Dict[str, Any], name: str = "state.json") -> None:
        save_json(self.path(name), state)

    # ---- 事件 ----
    def event(self, kind: str, **fields: Any) -> Dict[str, Any]:
        row = {"ts": round(time.time(), 3), "kind": kind, **fields}
        try:
            self._events.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        except (OSError, ValueError):
            pass
        return row

    # ---- 周期 ----
    def _upgrade_trades(self) -> None:
        """旧版本写的 trades.csv 列少：把表头换成现在的（旧行缺的列留空），不然新行会和旧表头对不上。"""
        try:
            with open(self.trades_path, "r", encoding="utf-8", newline="") as f:
                header = next(csv.reader(f), None)
                if not header or header == TRADE_COLUMNS or not set(header) <= set(TRADE_COLUMNS):
                    return
                f.seek(0)
                rows = list(csv.DictReader(f))
            tmp = self.trades_path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=TRADE_COLUMNS, extrasaction="ignore")
                writer.writeheader()
                for row in rows:
                    writer.writerow({k: row.get(k) or "" for k in TRADE_COLUMNS})
            os.replace(tmp, self.trades_path)
        except (OSError, csv.Error):
            pass

    def trade(self, row: Dict[str, Any]) -> None:
        new = not os.path.exists(self.trades_path) or os.path.getsize(self.trades_path) == 0
        with open(self.trades_path, "a", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=TRADE_COLUMNS, extrasaction="ignore")
            if new:
                writer.writeheader()
            writer.writerow({k: row.get(k, "") for k in TRADE_COLUMNS})

    def read_trades(self, limit: Optional[int] = None) -> List[Dict[str, str]]:
        try:
            with open(self.trades_path, "r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
        except OSError:
            return []
        return rows[-limit:] if limit else rows

    # ---- 样本 ----
    def sample(self, row: Dict[str, Any], ts: float) -> None:
        day = _day(ts)
        if day != self._sample_day:
            if self._sample_file:
                self._sample_file.close()
            path = self.path(f"samples-{day}.csv")
            new = not os.path.exists(path) or os.path.getsize(path) == 0
            self._sample_file = open(path, "a", encoding="utf-8", newline="")
            self._sample_writer = csv.DictWriter(self._sample_file, fieldnames=SAMPLE_COLUMNS, extrasaction="ignore")
            if new:
                self._sample_writer.writeheader()
            self._sample_day = day
        self._sample_writer.writerow(row)

    def flush(self) -> None:
        if self._sample_file:
            try:
                self._sample_file.flush()
            except OSError:
                pass

    def close(self) -> None:
        self.flush()
        for f in (self._events, self._sample_file):
            try:
                if f:
                    f.close()
            except OSError:
                pass
