"""Normalize broker records and reconcile overlapping statement periods."""

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from parsers.fio_parser import parse_fio_csv
from parsers.ib_parser import parse_ib_csv


def asset(category):
    return {"Stocks": "Stocks", "Equity and Index Options": "Options"}.get(category)


def normalize(filename, content, account_hint):
    """Parse one upload without requiring a broker-specific filename."""
    with TemporaryDirectory() as directory:
        path = Path(directory) / "statement.csv"
        path.write_bytes(content)
        if re.search(rb"(?m)^(?:\xef\xbb\xbf)?(?:Statement|Trades|Account Information),", content):
            return normalize_ib(path, filename, account_hint)
        return normalize_fio(path, account_hint)


def event(kind, day, account, category, symbol, currency="", **fields):
    if not account or not category:
        raise ValueError("Missing account or asset class")
    return dict(kind=kind, day=day.isoformat(), account=account, asset_class=category,
                symbol=symbol, currency=currency, **fields)


def normalize_ib(path, filename, account_hint):
    statement = parse_ib_csv(str(path), portfolio=True)
    file_account = re.match(r"(U\d+)(?:_|\.)", filename, re.I)
    default = statement.account or (file_account[1].upper() if file_account else account_hint)
    events = []
    for trade in statement.trades:
        category = asset(trade.asset_category)
        multiplier = 1 if category == "Stocks" else trade.multiplier
        if not multiplier and category == "Options" and trade.price and trade.quantity:
            multiplier = round(abs(trade.proceeds / (trade.price * trade.quantity)), 8) or None
        events.append(event(
            "trade", trade.date, "IB / " + (trade.account or default), category,
            trade.symbol, trade.currency, quantity=trade.quantity, price=trade.price,
            gross=trade.proceeds, fee=trade.commission, fee_currency=trade.commission_currency,
            multiplier=multiplier,
            clock=trade.execution_time.isoformat() if trade.execution_time else "",
            trade_id=trade.trade_id, linked_id=trade.linked_id, instrument=trade.instrument_id,
            code=sorted(filter(None, re.split(r"\s*[;,]\s*", trade.code))),
        ))

    for transfer in statement.transfers:
        category = asset(transfer.asset_category)
        if not category or not transfer.quantity:
            continue
        account = "IB / " + (transfer.account or default)
        other = "IB / " + transfer.from_account if transfer.from_account not in ("", "--", "N/A") else ""
        incoming = transfer.direction.casefold() == "in"
        if transfer.direction.casefold() not in ("in", "out"):
            events.append(event("review", transfer.date, account, category, transfer.symbol,
                                transfer.currency, reason="Unsupported transfer direction"))
            continue
        source, target = (other, account) if incoming else (account, other)
        events.append(event("transfer", transfer.date, source or target, category, transfer.symbol,
                            transfer.currency, source=source, target=target,
                            quantity=abs(transfer.quantity),
                            side=-1 if (transfer.quantity < 0) == incoming else 1))
    for action in statement.corporate_actions:
        category = asset(action.asset_category)
        if not category:
            continue
        events.append(event(
            "split" if action.action_type == "split" else "review",
            action.date, "IB / " + (action.account or default), category, action.symbol,
            action.currency, ratio=action.split_ratio, reason=action.description,
        ))
    if statement.period_end:
        for kind, entries in (("mark", statement.marks), ("snapshot", statement.snapshots)):
            for position in entries:
                fields = dict(position)
                fields["account"] = "IB / " + (fields["account"] or default)
                events.append(event(kind, statement.period_end, **{
                    "account": fields.pop("account"), "category": fields.pop("asset_class"),
                    "symbol": fields.pop("symbol"), "currency": fields.pop("currency"), **fields,
                }))
    if not default and (not events or any(item["account"] == "IB / " for item in events)):
        raise ValueError("Enter the IB account for a statement without account information")
    if not events and not statement.period_end and not statement.dividends and not statement.withholding_taxes:
        raise ValueError("No recognizable IB statement data")
    return prepare("Interactive Brokers", events, statement.period_start, statement.period_end,
                   "IB / " + default if default else "")


def normalize_fio(path, account_hint):
    statement = parse_fio_csv(str(path), portfolio=True)
    if not account_hint:
        raise ValueError("Enter a Fio account name or number")
    account = "Fio / " + account_hint
    events = []
    for trade in statement.trades:
        quantity = abs(trade.quantity) * (1 if trade.direction == "buy" else -1)
        events.append(event("trade", trade.date, account, "Stocks", trade.symbol,
                            trade.currency, quantity=quantity, price=trade.price,
                            gross=-quantity * trade.price, fee=-abs(trade.commission),
                            fee_currency=trade.currency,
                            code=[], clock=trade.execution_time, trade_id=trade.trade_id,
                            instrument=trade.instrument_id, multiplier=1))
    for split in statement.splits:
        events.append(event("split", split.date, account, "Stocks", split.symbol,
                            ratio=split.split_ratio, reason="Fio stock split"))
    for day, symbol, reason in statement.warnings:
        events.append(event("review", day, account, "Stocks", symbol, reason=reason))
    first = min((item.date for item in statement.dividends + statement.withholding_taxes), default=None)
    last = max((item.date for item in statement.dividends + statement.withholding_taxes), default=None)
    return prepare("Fio e-Broker", events, first, last, account)


def prepare(broker, events, start, end, default_account):
    for item in events:
        if item["day"] > date.today().isoformat():
            raise ValueError("Statement contains future-dated activity")
        if item["kind"] in ("trade", "mark", "snapshot"):
            if not re.fullmatch(r"[A-Z]{3}", item["currency"]) or not item["symbol"].strip():
                raise ValueError("Missing instrument or invalid currency")
        for value in item.values():
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("Statement contains a non-finite number")
    dates = [item["day"] for item in events]
    if start:
        dates.append(start.isoformat())
    if end:
        dates.append(end.isoformat())
    accounts = sorted({item["account"] for item in events} or {default_account})
    warnings = [f'{item["day"]} · {item["symbol"]} · {item["reason"]}'
                for item in events if item["kind"] == "review"]
    return dict(broker=broker, events=events, accounts=accounts, warnings=warnings,
                start=min(dates, default=None), end=max(dates, default=None))


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def identity(item):
    kind = item["kind"]
    base = [kind, item["account"]]
    if kind == "trade" and item["trade_id"]:
        return base + [item["trade_id"]]
    base += [item["day"], item["asset_class"], item["symbol"], item["currency"]]
    if kind == "trade":
        return base + [item["clock"], item["quantity"], item["price"]]
    if kind == "transfer":
        return base + [item["source"], item["target"], item["side"], item["quantity"]]
    if kind == "review":
        return base + [item["reason"]]
    return base


def reconcile(uploads, resolutions):
    """Keep the maximum observed count of identical rows across overlapping files."""
    groups = defaultdict(dict)
    for upload in uploads:
        counts = Counter()
        for item in upload["events"]:
            key = fingerprint(identity(item))
            variant = fingerprint(item)
            # Stable broker IDs identify a single event. Rows without IDs may repeat.
            slot = counts[key, variant] if not item.get("trade_id") else 0
            counts[key, variant] += 1
            variants = groups[key, slot]
            if variant not in variants:
                variants[variant] = dict(id=variant, event=item, files=[])
            if upload["filename"] not in variants[variant]["files"]:
                variants[variant]["files"].append(upload["filename"])

    events, conflicts = [], []
    for (key, slot), variants in groups.items():
        if len(variants) == 1:
            events.append(next(iter(variants.values()))["event"])
            continue
        conflict_id = f"{key}:{slot}"
        decision = resolutions.get(conflict_id)
        if decision in variants:
            events.append(variants[decision]["event"])
        elif decision != "exclude":
            decision = None
        conflicts.append(dict(id=conflict_id, decision=decision, variants=list(variants.values())))
    return events, conflicts
