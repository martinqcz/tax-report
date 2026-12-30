"""Tax report generator - main entry point."""

import argparse
from collections import Counter
import glob
import io
import os
import re
import sys

from parsers.ib_parser import IBStatement, parse_ib_csv
from parsers.fio_parser import parse_fio_csv
from parsers.manual_parser import parse_manual_csv
from position_tracker import PositionTracker
from cnb_rates import enable_yearly_rate_mode
from report import (
    generate_stock_sales_report,
    generate_dividend_report,
    generate_options_report,
    DividendEntry,
    WithholdingTaxEntry,
)

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
OUTPUT_DIR = os.path.join(os.path.dirname(__file__), "output")


def ib_events(stmt, account):
    for trade in stmt.trades:
        yield ("trade", trade.date, trade, account)
    for xfer in stmt.transfers:
        if xfer.direction == "Out" and xfer.quantity < 0 and xfer.from_account != account:
            yield ("transfer", xfer.date, xfer, account)
    for action in stmt.corporate_actions:
        yield ("corporate_action", action.date, action, account)


def fio_events(stmt, account):
    for trade in stmt.trades:
        yield (trade.direction, trade.date, trade, account)
    for split in stmt.splits:
        yield ("fio_split", split.date, split, account)


def process_ib_statement(tracker: PositionTracker, stmt, account: str):
    process_events(tracker, ib_events(stmt, account))


def process_fio_statement(tracker: PositionTracker, stmt, account: str):
    process_events(tracker, fio_events(stmt, account))


def process_events(tracker, events):
    # Apply the same ordering across brokers and years, including manual history.
    priority = {"transfer": 0, "corporate_action": 1, "split": 1, "fio_split": 1}
    for event_type, _, event, account in sorted(events, key=lambda e: (e[1], priority.get(e[0], 2))):
        if event_type == "trade":
            trade = event
            if trade.asset_category == "Stocks":
                if trade.quantity > 0:
                    tracker.add_buy(account, trade.symbol, trade.quantity,
                                    trade.price, trade.currency, trade.date, trade.commission)
                elif trade.quantity < 0:
                    tracker.process_sell(account, trade.symbol, trade.quantity,
                                         trade.price, trade.currency, trade.date, trade.commission)
            elif trade.asset_category == "Equity and Index Options":
                tracker.process_option_trade(
                    account, trade.symbol, trade.quantity, trade.price,
                    trade.currency, trade.date, trade.commission, trade.code,
                    realized_pl=trade.realized_pl, proceeds=trade.proceeds)

        elif event_type == "transfer":
            xfer = event
            to_account = xfer.from_account
            if xfer.asset_category == "Stocks":
                tracker.transfer(account, to_account, xfer.symbol,
                                 abs(xfer.quantity), xfer.date)
            elif xfer.asset_category == "Equity and Index Options":
                tracker.transfer_options(account, to_account, xfer.symbol,
                                          abs(xfer.quantity), xfer.date)

        elif event_type == "corporate_action":
            ca = event
            if ca.action_type == "split":
                tracker.process_split(account, ca.symbol, ca.quantity, ca.split_ratio)
        elif event_type == "fio_split":
            tracker.process_split(account, event.symbol, event.new_shares, event.split_ratio)
        elif event_type == "split":
            tracker.process_split(account, event.symbol, event.quantity)
        elif event_type in ("buy", "sell"):
            apply_trade = tracker.add_buy if event_type == "buy" else tracker.process_sell
            apply_trade(account, event.symbol, event.quantity, event.price,
                        event.currency, event.date, event.commission)


def collect_dividends_and_taxes(ib_stmts, fio_stmts, year: int):
    """Collect dividends and withholding taxes for the given year."""
    dividends = []
    withholding_taxes = []

    for stmt in ib_stmts:
        for d in stmt.dividends:
            if d.date.year == year:
                dividends.append(DividendEntry(
                    date=d.date, symbol=d.symbol, amount=d.amount,
                    currency=d.currency, country=d.country,
                ))
        for t in stmt.withholding_taxes:
            if t.date.year == year:
                withholding_taxes.append(WithholdingTaxEntry(
                    date=t.date, symbol=t.symbol, amount=t.amount,
                    currency=t.currency, country=t.country,
                ))

    for stmt in fio_stmts:
        for d in stmt.dividends:
            if d.date.year == year:
                dividends.append(DividendEntry(
                    date=d.date, symbol=d.symbol, amount=d.amount,
                    currency=d.currency, country=d.country,
                ))
        for t in stmt.withholding_taxes:
            if t.date.year == year:
                withholding_taxes.append(WithholdingTaxEntry(
                    date=t.date, symbol=t.symbol, amount=t.amount,
                    currency=t.currency, country=t.country,
                ))

    return dividends, withholding_taxes


def discover_ib_files(person_dir: str) -> dict[str, list[tuple[int, list[str]]]]:
    """Discover IB CSV files grouped by account and year, sorted by year.

    Supports annual statements (U1234567_2025_2025.csv),
    daily statements (U1234567_20250315.csv), and custom date range
    statements (U1234567_20251201_20251231.csv). Multiple files for
    the same account+year are grouped together for dedup merging.

    Returns: {account_id: [(year, [filepath, ...]), ...]}
    """
    # Collect all files per (account, year)
    by_account_year: dict[tuple[str, int], list[str]] = {}
    pattern = os.path.join(person_dir, "U*_*.csv")
    for filepath in glob.glob(pattern):
        basename = os.path.basename(filepath)
        # Include a range in every year it covers, even when there is
        # no separate annual statement for the following year.
        match = re.fullmatch(r"(U\d+)_(\d{4})(?:\d{4})?_(\d{4})(?:\d{4})?\.csv", basename)
        if match:
            account_id, start, end = match.groups()
            for year in range(int(start), int(end) + 1):
                by_account_year.setdefault((account_id, year), []).append(filepath)
            continue
        # Daily format: U1234567_20250315.csv
        match = re.match(r"(U\d+)_(\d{4})\d{4}\.csv", basename)
        if match:
            account_id = match.group(1)
            year = int(match.group(2))
            by_account_year.setdefault((account_id, year), []).append(filepath)

    # Group by account, sorted by year
    accounts: dict[str, list[tuple[int, list[str]]]] = {}
    for (account_id, year), filepaths in sorted(by_account_year.items()):
        accounts.setdefault(account_id, []).append((year, sorted(filepaths)))

    for account_id in accounts:
        accounts[account_id].sort(key=lambda x: x[0])

    return accounts


def load_ib_statement(filepaths: list[str], year: int) -> IBStatement:
    """Merge overlapping statements for one account and keep only this year."""
    stmt = parse_ib_csv(filepaths[0])
    for filepath in filepaths[1:]:
        other = parse_ib_csv(filepath)
        stmt.merge(other)
    for records in (stmt.trades, stmt.dividends, stmt.withholding_taxes,
                    stmt.transfers, stmt.corporate_actions):
        records[:] = [record for record in records if record.date.year == year]
    return stmt


def discover_fio_files(person_dir: str) -> list[tuple[int, str]]:
    """Discover Fio CSV files sorted by year.

    Returns: [(year, filepath), ...]
    """
    files = []
    pattern = os.path.join(person_dir, "Fio Obchody *.csv")
    for filepath in glob.glob(pattern):
        basename = os.path.basename(filepath)
        match = re.search(r"(\d{4})", basename)
        if match:
            year = int(match.group(1))
            files.append((year, filepath))

    files.sort(key=lambda x: x[0])
    return files


def buy_key(account, trade):
    return (account, trade.symbol, trade.date, trade.quantity, trade.price,
            trade.currency, abs(trade.commission))


def process_person(person_name: str, person_dir: str, year: int):
    """Process all accounts for a person and generate reports for the given year."""
    print("\n" + "=" * 80)
    print(f"  PROCESSING: {person_name}")
    print("=" * 80)

    tracker = PositionTracker()

    # Discover all available data files
    ib_accounts = discover_ib_files(person_dir)
    fio_files = discover_fio_files(person_dir)

    events = []
    statement_ends = {}
    target_ib_stmts = []
    target_fio_stmts = []
    for account, year_files in sorted(ib_accounts.items()):
        for file_year, filepaths in year_files:
            if file_year > year:
                continue
            names = ", ".join(os.path.basename(f) for f in filepaths)
            print(f"  Loading {file_year}: {names}")
            stmt = load_ib_statement(filepaths, file_year)
            events.extend(ib_events(stmt, account))
            if file_year == year:
                target_ib_stmts.append(stmt)
                if stmt.period_end:
                    statement_ends[account] = stmt.period_end

    for file_year, filepath in fio_files:
        if file_year > year:
            continue
        print(f"  Loading {file_year}: {os.path.basename(filepath)}")
        stmt = parse_fio_csv(filepath)
        events.extend(e for e in fio_events(stmt, "Fio") if e[1].year <= year)
        if file_year == year:
            target_fio_stmts.append(stmt)

    manual_file = os.path.join(person_dir, "manual_transactions.csv")
    if os.path.exists(manual_file):
        print("  Loading manual transactions: manual_transactions.csv")
        # A manual purchase can overlap a later import of broker history.
        # Pair copies one-to-one so repeated orders retain their multiplicity.
        broker_buys = Counter(
            buy_key(account, event) for kind, _, event, account in events
            if kind == "buy" or (kind == "trade" and event.asset_category == "Stocks"
                                 and event.quantity > 0)
        )
        for txn in parse_manual_csv(manual_file):
            if txn.date.year > year:
                continue
            key = buy_key(txn.account, txn)
            if txn.type == "buy" and broker_buys[key]:
                broker_buys[key] -= 1
                print(f"  Skipping duplicate manual buy: {txn.symbol} {txn.quantity:g} on {txn.date}")
                continue
            events.append((txn.type, txn.date, txn, txn.account))

    process_events(tracker, events)

    # --- Step 3: Collect dividends and taxes ---
    dividends, withholding_taxes = collect_dividends_and_taxes(
        target_ib_stmts, target_fio_stmts, year)

    # --- Step 4: Generate reports ---
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    stock_sales = tracker.get_stock_sales(year)
    generate_stock_sales_report(stock_sales, person_name, OUTPUT_DIR, year)

    generate_dividend_report(dividends, withholding_taxes, person_name, OUTPUT_DIR, year)

    option_records = tracker.get_option_records(year)
    open_options = tracker.get_open_option_positions(year, statement_ends)
    generate_options_report(option_records, person_name, OUTPUT_DIR, year, open_options)


class TeeWriter:
    """Write to two streams simultaneously."""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, data):
        for s in self.streams:
            s.write(data)

    def flush(self):
        for s in self.streams:
            s.flush()


def main():
    parser = argparse.ArgumentParser(
        description="Czech tax report generator",
        usage="%(prog)s <year> [--yearly-rate]\n\n  Examples:\n    python3 main.py 2025\n    python3 main.py 2025 --yearly-rate",
    )
    parser.add_argument("year", type=int,
                        help="Calendar year to generate the report for (e.g. 2025)")
    parser.add_argument("--yearly-rate", action="store_true",
                        help="Use 'Jednotný kurz' (unified yearly rate from MF ČR) instead of daily CNB rates")
    args = parser.parse_args()
    year = args.year

    if args.yearly_rate:
        print(f"\n  Fetching Jednotný kurz (unified yearly rate) for {year}...")
        enable_yearly_rate_mode(year)

    rate_label = "jednotný kurz" if args.yearly_rate else "daily CNB"
    print(f"\n  TAX REPORT GENERATOR {year} (exchange rates: {rate_label})")
    print("  " + "=" * 40)

    # Process each person directory found in data/
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    for entry in sorted(os.listdir(DATA_DIR)):
        person_dir = os.path.join(DATA_DIR, entry)
        if os.path.isdir(person_dir) and not entry.startswith("."):
            # Tee stdout to capture output for file while still printing to console
            original_stdout = sys.stdout
            capture = io.StringIO()
            sys.stdout = TeeWriter(original_stdout, capture)
            try:
                process_person(entry, person_dir, year)
            finally:
                sys.stdout = original_stdout

            report_path = os.path.join(OUTPUT_DIR, f"{entry}_report_{year}.txt")
            with open(report_path, "w", encoding="utf-8") as f:
                f.write(capture.getvalue())
            print(f"\n  -> Report saved: {report_path}")

    print(f"\n{'='*80}")
    print(f"  All reports generated in: {OUTPUT_DIR}")
    print(f"{'='*80}\n")


if __name__ == "__main__":
    main()
