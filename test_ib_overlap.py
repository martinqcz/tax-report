import csv
import tempfile
import unittest
from pathlib import Path

from main import discover_ib_files, load_ib_statement


class StatementOverlapTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def statement(self, period, *timestamps):
        path = self.root / f"U123_{period}.csv"
        with path.open("w", newline="") as stream:
            writer = csv.writer(stream)
            for timestamp in timestamps:
                writer.writerow(["Trades", "Data", "Order", "Stocks", "USD",
                                 "ABC", timestamp, 1, 10, 10, -10, -1, 11, 0, 0, "O"])
        return str(path)

    def test_cross_year_statement(self):
        january = "2026-01-02, 10:00:00"
        self.statement("20251201_20260130", "2025-12-30, 12:00:00", january)
        self.statement("2026_2026", january, "2026-02-01")
        groups = dict(discover_ib_files(str(self.root))["U123"])
        for year, expected in [(2025, ["2025-12-30"]), (2026, ["2026-01-02", "2026-02-01"])]:
            trades = load_ib_statement(groups[year], year).trades
            self.assertEqual([t.date.isoformat() for t in trades], expected)

    def test_distinct_times_and_repeated_orders(self):
        first = "2026-01-02, 10:00:00"
        second = "2026-01-02, 10:00:01"
        daily = self.statement("20260102", first)
        annual = self.statement("2026_2026", first, first, second)
        for paths in ([daily, annual], [annual, daily]):
            trades = load_ib_statement(paths, 2026).trades
            self.assertCountEqual([str(t.execution_time) for t in trades],
                                  ["10:00:00", "10:00:00", "10:00:01"])

    def test_expiry_uses_latest_statement_per_account(self):
        from datetime import date
        from main import process_ib_statement
        from position_tracker import PositionTracker

        paths = []
        for day in (24, 21):
            path = self.root / f"U123_202612{day}.csv"
            with path.open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["Statement", "Data", "Period", f"December {day}, 2026"])
                for expiry in (23, 31):
                    writer.writerow(["Trades", "Data", "Order", "Equity and Index Options",
                                     "USD", f"NU {expiry}DEC26 13 C", "2026-12-21",
                                     -2, 0.24, 0, 48, -1, 0, 0, 0, "O"])
            paths.append(str(path))

        stmt = load_ib_statement(paths, 2026)
        self.assertEqual(stmt.period_end, date(2026, 12, 24))
        tracker = PositionTracker()
        for account in ("U123", "U456"):
            process_ib_statement(tracker, stmt, account)
        positions = tracker.get_open_option_positions(
            2026, {"U123": stmt.period_end, "U456": date(2026, 12, 31)})
        self.assertEqual([(p.account, p.symbol, p.quantity) for p in positions],
                         [("U123", "NU 31DEC26 13 C", -2)])
