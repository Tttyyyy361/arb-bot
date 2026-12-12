"""落盘：旧版本的 trades.csv 升级表头。"""
import csv
import os
import tempfile
import unittest

from hedgebot.store import TRADE_COLUMNS, Store

OLD_COLUMNS = TRADE_COLUMNS[:-4]


class TradesUpgradeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "trades.csv")

    def write_old(self, rows):
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=OLD_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)

    def test_old_file_gets_the_new_header_and_rows_stay_aligned(self):
        self.write_old([{**{k: "" for k in OLD_COLUMNS}, "id": "old-1", "net_usd": "-0.0066", "note": "旧的一行"}])
        store = Store(self.tmp.name)
        self.addCleanup(store.close)
        store.trade({"id": "new-1", "net_usd": 0.01, "note": "", "open_hl_slip_bp": 0.0, "close_lt_slip_bp": 1.5})
        rows = store.read_trades()
        self.assertEqual([r["id"] for r in rows], ["old-1", "new-1"])
        self.assertEqual((rows[0]["net_usd"], rows[0]["note"], rows[0]["open_hl_slip_bp"]), ("-0.0066", "旧的一行", ""))
        self.assertEqual((rows[1]["open_hl_slip_bp"], rows[1]["close_lt_slip_bp"], rows[1]["note"]), ("0.0", "1.5", ""))
        with open(self.path, encoding="utf-8", newline="") as f:
            self.assertEqual(next(csv.reader(f)), TRADE_COLUMNS)

    def test_current_or_unknown_files_are_left_alone(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("something,else\n1,2\n")
        Store(self.tmp.name).close()
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "something,else\n1,2\n")
        os.remove(self.path)
        store = Store(self.tmp.name)
        self.addCleanup(store.close)
        store.trade({"id": "a"})
        self.assertEqual(store.read_trades()[0]["id"], "a")


if __name__ == "__main__":
    unittest.main()
