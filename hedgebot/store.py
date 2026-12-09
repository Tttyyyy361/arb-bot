"""落盘：状态、事件、成交周期、价差样本。全部在 data_dir 下，纯文本，方便事后统计。

  state.json            当前持仓 / 锁 / 当日盈亏（原子替换、0600；重启后接着用，但实盘启动时以交易所实仓为准）
  events.jsonl          每一次信号、下单、结局、异常的完整记录（审计用，只追加）
  trades.csv            每个完整周期一行（开仓 → 平仓）：发现价差、实际成交价差、四条腿成交价、手续费、净利
  samples-YYYYMMDD.csv  同步价差样本（两边行情到达时间差 <= sync_ms 的那些），每个合约按 sample_interval_sec 节流
  baseline.json         正常基差的滚动样本
"""
from __future__ import annotations

import csv
import json
import os
import time
from typing import Any, Dict, List, Optional

TRADE_COLUMNS = [
    "id", "mode", "symbol", "direction", "opened_at", "closed_at", "hold_sec",
    "qty_hl", "qty_lt", "notional_usd",
    "signal_entry_bp", "fill_entry_bp", "open_slip_bp", "normal_bp", "net_normal_bp_at_open",
    "hl_open_px", "lt_open_px", "hl_close_px", "lt_close_px",
    "signal_close_net_bp", "gross_usd", "fee_usd", "net_usd", "net_bp", "fee_estimated",
    "close_reason", "open_skew_ms", "open_hl_ms", "open_lt_ms", "close_hl_ms", "close_lt_ms", "note",
]

SAMPLE_COLUMNS = [
    "ts_ms", "symbol", "skew_ms", "hl_bid", "hl_ask", "lt_bid", "lt_ask", "hl_bid_sz", "hl_ask_sz",
    "qty", "basis_bp", "entry_long_lt_bp", "entry_long_hl_bp", "exit_cross_bp", "fees_bp",
    "normal_bp", "net_normal_long_lt_bp", "net_normal_long_hl_bp", "al_entry_long_lt_bp", "al_entry_long_hl_bp",
    "hl_lag_ms", "lt_lag_ms",
]


def _day(ts: float) -> str:
    return time.strftime("%Y%m%d", time.gmtime(ts))


class Store:
    def __init__(self, data_dir: str):
        self.dir = os.path.abspath(os.path.expanduser(data_dir))
        os.makedirs(self.dir, exist_ok=True)
        self.state_path = os.path.join(self.dir, "state.json")
        self.events_path = os.path.join(self.dir, "events.jsonl")
        self.trades_path = os.path.join(self.dir, "trades.csv")
        self.baseline_path = os.path.join(self.dir, "baseline.json")
        self.pause_path = os.path.join(self.dir, "PAUSE")
        self._events = open(self.events_path, "a", encoding="utf-8", buffering=1)
        self._sample_day = ""
        self._sample_file = None
        self._sample_writer = None
        self._sample_rows = 0

    # ---- 状态 ----
    def load_state(self) -> Dict[str, Any]:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_state(self, state: Dict[str, Any]) -> None:
        tmp = self.state_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    # ---- 事件 ----
    def event(self, kind: str, **fields: Any) -> Dict[str, Any]:
        row = {"ts": round(time.time(), 3), "kind": kind, **fields}
        try:
            self._events.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        except (OSError, ValueError):
            pass
        return row

    # ---- 周期 ----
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
            path = os.path.join(self.dir, f"samples-{day}.csv")
            new = not os.path.exists(path) or os.path.getsize(path) == 0
            self._sample_file = open(path, "a", encoding="utf-8", newline="")
            self._sample_writer = csv.DictWriter(self._sample_file, fieldnames=SAMPLE_COLUMNS, extrasaction="ignore")
            if new:
                self._sample_writer.writeheader()
            self._sample_day = day
        self._sample_writer.writerow(row)
        self._sample_rows += 1

    def flush(self) -> None:
        if self._sample_file:
            try:
                self._sample_file.flush()
            except OSError:
                pass

    def paused_by_file(self) -> bool:
        return os.path.exists(self.pause_path)

    def close(self) -> None:
        self.flush()
        for f in (self._events, self._sample_file):
            try:
                if f:
                    f.close()
            except OSError:
                pass
