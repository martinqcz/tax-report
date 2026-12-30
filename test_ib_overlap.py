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

    def test_transfer_and_fifo_are_independent_of_report_year(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        import main
        from position_tracker import PositionTracker

        (self.root / "manual_transactions.csv").write_text(
            "account,symbol,date,quantity,price,commission,currency,type\n"
            "U999,ABC,2019-01-01,7,10,1,USD,buy\n"
            "U999,ABC,2022-01-01,13,20,1,USD,buy\n"
        )
        (self.root / "U999_2022_2022.csv").write_text(
            "Trades,Data,Order,Stocks,USD,ABC,2022-01-01,13,20,20,-260,-1,261,0,0,O\n"
        )
        (self.root / "U999_2025_2025.csv").write_text(
            "Transfers,Data,Stocks,USD,ABC,2025-06-20,Internal,Out,--,U123,-20\n"
        )
        (self.root / "U123_2025_2025.csv").write_text(
            "Trades,Data,Order,Stocks,USD,ABC,2025-12-09,-20,30,30,600,-1,0,0,0,C\n"
        )
        for year in (2025, 2026):
            tracker = PositionTracker()
            with (self.subTest(year=year), redirect_stdout(io.StringIO()) as output,
                  patch.object(main, "PositionTracker", return_value=tracker),
                  patch.object(main, "OUTPUT_DIR", str(self.root)),
                  patch.object(main, "generate_stock_sales_report"),
                  patch.object(main, "generate_options_report"),
                  patch.object(main, "generate_dividend_report")):
                main.process_person("Test", str(self.root), year)
                self.assertNotIn("MISSING BUY", output.getvalue())
                self.assertEqual([(s.buy_date.year, s.sell_quantity) for s in tracker.sales],
                                 [(2019, 7), (2022, 13)])
                self.assertFalse(tracker.lots["U999", "ABC"])

    def test_split_and_partial_sales_preserve_remaining_lots(self):
        from datetime import date
        from position_tracker import PositionTracker

        tracker = PositionTracker()
        for year in (2015, 2016):
            tracker.add_buy("Fio", "ABC", 10, 100, "USD", date(year, 1, 1))
        tracker.process_split("Fio", "ABC", 60)
        for day, quantity in enumerate((20, 30), 1):
            tracker.process_sell("Fio", "ABC", quantity, 50, "USD", date(2026, 1, day))
        self.assertEqual([(s.buy_date.year, s.sell_quantity) for s in tracker.sales],
                         [(2015, 20), (2015, 20), (2016, 10)])
        self.assertEqual(tracker.lots["Fio", "ABC"][0].quantity, 30)
