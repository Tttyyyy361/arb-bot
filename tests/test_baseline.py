import os
import tempfile
import unittest

import helpers  # noqa: F401

from hedgebot.baseline import Baseline, summarize


class BaselineTest(unittest.TestCase):
    def test_needs_enough_span_and_samples(self):
        b = Baseline(window_sec=600, min_sec=60, sample_sec=2)
        for i in range(29):
            b.add("NVDA", 1000 + i * 2, 3.0)
        self.assertIsNone(b.normal("NVDA", now=1060))          # 只有 29 条
        b.add("NVDA", 1058, 3.0)
        self.assertIsNone(b.normal("NVDA", now=1058.5))        # 30 条但只跨了 58 秒
        b = Baseline(window_sec=600, min_sec=60, sample_sec=2)
        for i in range(40):
            b.add("NVDA", 1000 + i * 2, 3.0 + (i % 3 - 1))     # 2, 3, 4 循环
        normal = b.normal("NVDA", now=1079)
        self.assertIsNotNone(normal)
        self.assertEqual(normal.median, 3.0)
        self.assertEqual(normal.count, 40)
        self.assertIsNone(b.normal("AAPL", now=1079))

    def test_window_drops_old_samples_and_stale_data_is_not_normal(self):
        b = Baseline(window_sec=100, min_sec=20, sample_sec=2)
        for i in range(50):
            b.add("NVDA", 1000 + i * 2, 10.0)                  # 旧水平
        for i in range(50):
            b.add("NVDA", 1100 + i * 2, 2.0)                   # 新水平
        normal = b.normal("NVDA", now=1199)
        self.assertEqual(normal.median, 2.0)                   # 旧的已经滑出窗口
        # 行情断了很久：老样本不能当「现在的正常水平」
        self.assertIsNone(b.normal("NVDA", now=1199 + 90))

    def test_out_of_order_rows_are_ignored(self):
        b = Baseline(window_sec=600, min_sec=10, sample_sec=2)
        b.add("NVDA", 1000, 1.0)
        b.add("NVDA", 999, 50.0)
        b.add("NVDA", 1000, 50.0)
        self.assertEqual(b.progress("NVDA"), (1, 0.0))

    def test_save_and_load_keep_only_the_window(self):
        b = Baseline(window_sec=100, min_sec=20, sample_sec=2)
        for i in range(60):
            b.add("NVDA", 1000 + i * 2, float(i))
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "baseline.json")
            b.save(path)
            again = Baseline(window_sec=100, min_sec=20, sample_sec=2)
            # 重启时已经过了 30 秒：只留窗口内的
            loaded = again.load(path, now=1118 + 30)
            self.assertEqual(loaded, len([t for t in range(1000, 1120, 2) if t >= 1148 - 100]))
            self.assertEqual(again.load(os.path.join(directory, "missing.json")), 0)
            with open(path, "w") as f:
                f.write("{broken")
            self.assertEqual(Baseline(100, 20).load(path), 0)

    def test_summary_statistics(self):
        s = summarize([1, 2, 3, 4, 100], 60)
        self.assertEqual(s.median, 3)
        self.assertEqual(s.mad, 1)                             # 离群值不影响
        self.assertAlmostEqual(s.p10, 1.4)
        self.assertEqual(summarize([7.0], 0).median, 7.0)


if __name__ == "__main__":
    unittest.main()
