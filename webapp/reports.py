"""Year-specific taxable cash flows, valuations and exchange rates."""

import csv
import io
import json
from collections import defaultdict
from datetime import date
from pathlib import Path

import requests

from cnb_rates import get_daily_rate
from webapp.imports import reconcile
from webapp.portfolio import Portfolio

ANNUAL = json.loads(Path(__file__).with_name("annual_rates.json").read_text())
DAILY_SOURCE = "https://www.cnb.cz/en/faq/Format-of-the-foreign-exchange-market-rates"


class ExchangeRates:
    def __init__(self, mode):
        self.mode = mode
        self.rates = {}
        self.sources = {}
        self.missing = set()

    def convert(self, amount, currency, day):
        if currency == "CZK":
            return amount
        period = day[:4] if self.mode == "annual" else day
        key = currency, period
        if key not in self.rates:
            try:
                if self.mode == "annual":
                    table = ANNUAL[period]
                    self.sources[period] = table["source"]
                    self.rates[key] = table["rates"][currency]
                else:
                    self.sources["CNB daily fixing"] = DAILY_SOURCE
                    self.rates[key] = get_daily_rate(currency, date.fromisoformat(day))
            except (KeyError, ValueError, OSError, requests.RequestException):
                self.rates[key] = None
                self.missing.add(key)
        rate = self.rates[key]
        return amount * rate if rate is not None else None


def build_report(uploads, marks, resolutions, year, mode, fx_factory=ExchangeRates):
    today = date.today()
    starts = [item["start"] for item in uploads if item["start"]]
    ends = [item["end"] for item in uploads if item["end"]]
    latest = min(max(ends, default=today.isoformat()), today.isoformat())
    years = list(range(today.year, int(min(starts, default=latest)[:4]) - 1, -1))
    year = year if year in years else int(latest[:4])
    cutoff = latest if year == today.year else f"{year}-12-31"
    cutoff = max(cutoff, f"{year}-01-01") if year == today.year else cutoff
    events, conflicts = reconcile(uploads, resolutions)
    fx = fx_factory(mode)
    current = Portfolio(latest, year, fx)
    current.replay(events)
    annual = Portfolio(cutoff, year, fx)
    annual.replay(events)
    for conflict in conflicts:
        if conflict["decision"] is None:
            for item in (variant["event"] for variant in conflict["variants"]):
                for book in (current, annual):
                    if item["day"] <= book.cutoff:
                        book.warn(item, "Conflicting statement records", affects_tax=item["kind"] != "mark")
                break
    all_marks = events + marks
    open_positions = current.positions(all_marks, today.isoformat())
    short_positions = [position for position in annual.positions(all_marks, cutoff)
                       if position["side"] == "Short"]
    for book, positions in ((current, open_positions), (annual, short_positions)):
        affected = {(w["asset_class"], w["symbol"]) for w in book.warnings}
        for position in positions:
            category, symbol = position["asset_class"], position["symbol"]
            position["incomplete"] = ((category, symbol) in affected or (category, "") in affected
                                      or position["pl"] is None or position["czk"] is None)

    totals = summarize(annual)
    closed = defaultdict(list)
    for lot in annual.closed:
        closed[lot["asset_class"], lot["symbol"], lot["currency"], lot["side"], lot["account"]].append(lot)
    incomplete = any(row["incomplete"] for row in totals)
    return dict(year=year, years=years, year_to_date=year == today.year, mode=mode,
                cutoff=cutoff, current_cutoff=latest, positions=open_positions,
                short_positions=short_positions, closed=list(closed.values()), totals=totals,
                short_flows=[item for item in annual.flows if item["reason"].startswith("Short")],
                taxable_czk=sum(row["taxable_base_czk"] or 0 for row in totals),
                incomplete=incomplete, warnings=unique_warnings(annual.warnings),
                current_warnings=unique_warnings(current.warnings),
                conflicts=conflicts, missing_rates=sorted(fx.missing), sources=fx.sources)


def unique_warnings(warnings):
    return [dict(row) for row in dict.fromkeys(tuple(warning.items()) for warning in warnings)]


def summarize(book):
    totals = {category: dict(asset_class=category, original={}, taxable_original={},
                            czk=0, taxable_czk=0, incomplete=False, pl_incomplete=False)
              for category in ("Stocks", "Options")}
    for item in book.closed:
        row = totals[item["asset_class"]]
        currency = item["currency"]
        row["original"][currency] = row["original"].get(currency, 0) + (item["pl"] or 0)
        row["czk"] += item["czk"] or 0
        row["pl_incomplete"] |= item["pl"] is None or item["czk"] is None
    for item in book.flows:
        row = totals[item["asset_class"]]
        currency = item["currency"]
        original = row["taxable_original"]
        original[currency] = original.get(currency, 0) + item["cash_gross"]
        fee_currency = item["fee_currency"]
        if item["cash_fee"]:
            original[fee_currency] = original.get(fee_currency, 0) + item["cash_fee"]
        row["taxable_czk"] += item["czk"] or 0
        row["incomplete"] |= item["czk"] is None
    for warning in book.warnings:
        if warning["affects_tax"]:
            row = totals[warning["asset_class"]]
            row["incomplete"] = row["pl_incomplete"] = True
    for row in totals.values():
        row["taxable_base_czk"] = max(0, row["taxable_czk"])
    return list(totals.values())


CSV_FIELDS = ["section", "asset_class", "symbol", "account", "currency", "side", "opened",
              "day", "quantity", "opening_gross", "opening_fee", "opening_fee_currency", "opening_czk",
              "closing_gross", "closing_fee", "fee_currency",
              "closing_czk", "price", "marked", "market", "market_czk", "pl", "czk", "status",
              "taxable_original", "taxable_czk", "taxable_base_czk", "reason",
              "incomplete", "tax_year", "fx_method"]


def tax_csv(report):
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()

    def write(section, **fields):
        # Keep imported text inert in spreadsheets while preserving numeric values.
        safe = {key: ("'" + value if isinstance(value, str) and
                      value.lstrip().startswith(("=", "+", "-", "@")) else value)
                for key, value in fields.items()}
        writer.writerow(dict(safe, section=section, tax_year=report["year"], fx_method=report["mode"]))

    for lots in report["closed"]:
        for lot in lots:
            write("Closed lot", **dict(lot, quantity=lot["lot_quantity"]))
    for position in report["short_positions"]:
        for lot in position["lots"]:
            write("Open short lot", **dict(lot, incomplete=position["incomplete"]))
    for flow in report["short_flows"]:
        write("Short tax cash flow", **dict(flow, day=flow["cash_day"], pl=flow["amount"],
                                             closing_gross=flow["cash_gross"],
                                             closing_fee=flow["cash_fee"],
                                             quantity=flow["cash_quantity"]))
    for total in report["totals"]:
        for currency in sorted(total["original"].keys() | total["taxable_original"].keys()):
            write("Asset class subtotal", asset_class=total["asset_class"], currency=currency,
                  pl=total["original"].get(currency), taxable_original=total["taxable_original"].get(currency),
                  incomplete=total["incomplete"] or total["pl_incomplete"])
        write("Asset class total", **dict(total, currency="CZK", taxable_original=None,
                                          incomplete=total["incomplete"] or total["pl_incomplete"]))
    write("Taxable profit summary", taxable_base_czk=report["taxable_czk"],
          currency="CZK", incomplete=report["incomplete"])
    for warning in report["warnings"]:
        write("Review", **warning)
    for currency, period in report["missing_rates"]:
        write("FX unavailable", currency=currency, status=period)
    return buffer.getvalue()
