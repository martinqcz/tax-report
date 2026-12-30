"""Replay normalized broker events and value lots at a report cutoff."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date

from position_tracker import PositionTracker

EPSILON = 1e-9
TAXABLE = "Taxable"
EXEMPT = "Exempt · held more than 3 years"
ASSUMED = "Assumed exempt · purchase missing"
REVIEW = "Review · opening trade missing"


def older_than_three_years(opened, closed):
    start = date.fromisoformat(opened)
    try:
        anniversary = start.replace(year=start.year + 3)
    except ValueError:
        anniversary = start.replace(year=start.year + 3, day=28)
    return date.fromisoformat(closed) > anniversary


@dataclass
class Lot:
    quantity: float
    side: int
    opened: str | None
    gross_per_unit: float | None
    fee_per_unit: float | None
    multiplier: float | None
    fee_currency: str = ""


def key_for(item):
    return item["account"], item["asset_class"], item["symbol"], item["currency"]


def mark_key(item):
    return (item["instrument"] if item.get("instrument") else
            (item["account"].split(" / ", 1)[0], item["symbol"]))


def total_known(values):
    values = list(values)
    return sum(values) if all(value is not None for value in values) else None


class Portfolio:
    def __init__(self, cutoff, year, fx):
        self.cutoff = cutoff
        self.year = str(year)
        self.fx = fx
        self.lots = defaultdict(list)
        self.closed = []
        self.flows = []
        self.warnings = []
        self.marks = defaultdict(list)
        self.instruments = defaultdict(set)

    def convert(self, amount, item, day):
        if amount is None:
            return None
        if not amount:
            return 0
        return self.fx.convert(amount, item["currency"], day)

    def warn(self, item, reason, *, affects_tax=True):
        self.warnings.append(dict(**{key: item[key] for key in
            ("day", "account", "asset_class", "symbol")}, reason=reason,
            affects_tax=affects_tax))

    def net(self, gross, fee, currency, fee_currency, day):
        if gross is None:
            return None, None
        fee_currency = fee_currency or currency
        gross_czk = self.convert(gross, {"currency": currency}, day)
        fee_czk = self.convert(fee, {"currency": fee_currency}, day)
        czk = total_known([gross_czk, fee_czk])
        if fee_currency == currency or not fee:
            return gross + fee, czk
        rate = self.convert(1, {"currency": currency}, day)
        return (None if fee_czk is None or rate is None else gross + fee_czk / rate), czk

    def cash(self, item, gross, fee, reason, *, exchange_day=None, matched_quantity=None,
             fee_currency=None):
        if item["day"].startswith(self.year):
            day = exchange_day or item["day"]
            fee_currency = fee_currency or item.get("fee_currency") or item["currency"]
            net, czk = self.net(gross, fee, item["currency"], fee_currency, day)
            self.flows.append(dict(item, reason=reason, amount=net, cash_day=day,
                                   cash_quantity=matched_quantity, cash_gross=gross, cash_fee=fee,
                                   fee_currency=fee_currency, czk=czk))

    def close(self, item, lot, quantity, gross, fee, status):
        if not item["day"].startswith(self.year):
            return
        opening = None if lot.gross_per_unit is None else lot.gross_per_unit * quantity
        opening_fee = None if lot.fee_per_unit is None else lot.fee_per_unit * quantity
        net_opening, opening_czk = self.net(opening, opening_fee, item["currency"],
                                           lot.fee_currency, lot.opened)
        net_close, closing_czk = self.net(gross, fee, item["currency"],
                                         item.get("fee_currency"), item["day"])
        czk = total_known([opening_czk, closing_czk])
        self.closed.append(dict(
            **item, lot_quantity=quantity, side="Short" if lot.side < 0 else "Long",
            opened=lot.opened, opening_gross=opening, opening_fee=opening_fee,
            opening_fee_currency=lot.fee_currency or item["currency"], opening_czk=opening_czk,
            closing_gross=gross, closing_fee=fee, closing_czk=closing_czk,
            pl=total_known([net_opening, net_close]), czk=czk, status=status,
        ))
        if lot.side == -1:
            self.cash(item, gross, fee, "Short cover", matched_quantity=quantity)
        elif status == TAXABLE:
            self.cash(item, gross, fee, "Long closing cash flow", matched_quantity=quantity)
            self.cash(item, opening, opening_fee, "Long acquisition cost",
                      exchange_day=lot.opened, matched_quantity=quantity,
                      fee_currency=lot.fee_currency)

    def trade(self, item, linked):
        quantity = abs(item["quantity"])
        if quantity < EPSILON:
            self.warn(item, "Trade has zero quantity")
            return
        side = 1 if item["quantity"] > 0 else -1
        codes = set(item["code"])
        explicit_open = "O" in codes and "C" not in codes
        explicit_close = bool(codes & {"C", "Ep", "A", "Ex"})
        if item["asset_class"] == "Options" and codes & {"A", "Ex"} and not linked:
            self.warn(item, "Exercise or assignment needs a linked stock transaction")
            return
        gross_per = item["gross"] / quantity
        fee_per = item["fee"] / quantity
        lots = self.lots[key_for(item)]
        remaining = quantity
        if not explicit_open:
            opposing = [lot for lot in lots if lot.side == -side]
            for lot, matched in PositionTracker.consume_fifo(opposing, remaining, EPSILON):
                status = TAXABLE
                if lot.side > 0 and item["asset_class"] == "Stocks":
                    if not lot.opened:
                        status = ASSUMED
                    elif older_than_three_years(lot.opened, item["day"]):
                        status = EXEMPT
                elif not lot.opened:
                    status = REVIEW
                    self.warn(item, "Opening trade is missing")
                self.close(item, lot, matched, gross_per * matched, fee_per * matched, status)
                remaining -= matched
            lots[:] = [lot for lot in lots if lot.quantity > EPSILON]
        if remaining <= EPSILON:
            return
        missing_long = (side < 0 and item["asset_class"] == "Stocks" and "O" not in codes)
        if missing_long or (explicit_close and "O" not in codes):
            status = ASSUMED if missing_long else REVIEW
            unknown = Lot(remaining, -side, None, None, None, item["multiplier"])
            self.close(item, unknown, remaining, gross_per * remaining, fee_per * remaining, status)
            if status == REVIEW:
                self.warn(item, "Closing trade exceeds the known opening quantity")
            return
        lots.append(Lot(remaining, side, item["day"], gross_per, fee_per, item["multiplier"],
                        item.get("fee_currency", "")))
        if side < 0:
            self.cash(item, gross_per * remaining, fee_per * remaining, "Short opening proceeds",
                      matched_quantity=remaining)

    def transfer(self, item):
        source, target = item["source"], item["target"]
        remaining = item["quantity"]
        side = item["side"]
        source_lots = self.lots[key_for(dict(item, account=source))]
        target_lots = self.lots[key_for(dict(item, account=target))]
        eligible = [lot for lot in source_lots if lot.side == side] if source else []
        for lot, quantity in PositionTracker.consume_fifo(eligible, remaining, EPSILON):
            if target:
                target_lots.append(replace(lot, quantity=quantity))
                target_lots.sort(key=lambda candidate: candidate.opened or "")
            remaining -= quantity
        source_lots[:] = [lot for lot in source_lots if lot.quantity > EPSILON]
        if remaining > EPSILON:
            if target:
                multiplier = 1 if item["asset_class"] == "Stocks" else None
                target_lots.insert(0, Lot(remaining, side, None, None, None, multiplier))
            if side < 0 or not target or item["asset_class"] == "Options":
                self.warn(item, "Transfer quantity exceeds known lots")

    def split(self, item):
        ratio = item["ratio"]
        if not ratio or min(ratio) <= 0:
            self.warn(item, "Split ratio is missing")
            return
        factor = ratio[0] / ratio[1]
        for (account, category, symbol, currency), lots in self.lots.items():
            if (account, category, symbol) != key_for(item)[:3]:
                continue
            if item["currency"] and currency != item["currency"]:
                continue
            for lot in lots:
                lot.quantity *= factor
                if lot.gross_per_unit is not None:
                    lot.gross_per_unit /= factor
                    lot.fee_per_unit /= factor

    def snapshot(self, item):
        lots = self.lots[key_for(item)]
        side = -1 if item["quantity"] < 0 else 1
        known = sum(lot.quantity for lot in lots if lot.side == side)
        for lot in lots:
            if lot.side == side and lot.multiplier is None:
                lot.multiplier = item["multiplier"]
        missing = abs(item["quantity"]) - known
        if missing > EPSILON:
            lots.insert(0, Lot(missing, side, None, None, None, item["multiplier"]))
            if side < 0 or item["asset_class"] == "Options":
                self.warn(item, "Broker snapshot shows positions with missing opening trades")
        elif missing < -EPSILON:
            self.warn(item, "Broker snapshot quantity is lower than reconstructed lots")

    def replay(self, events):
        history = [item for item in events if item["day"] <= self.cutoff]
        linked_stock = {(item["account"], item["day"], item["trade_id"]) for item in history if
                        item["kind"] == "trade" and item["asset_class"] == "Stocks" and item["trade_id"]}
        priority = {"split": 0, "transfer": 1, "trade": 2, "snapshot": 3, "review": 4}
        for item in sorted(history, key=lambda e: (e["day"], priority.get(e["kind"], 5), e.get("clock", ""))):
            kind = item["kind"]
            key = key_for(item)
            if item.get("instrument"):
                self.instruments[key].add(item["instrument"])
            if kind == "trade":
                self.trade(item, (item["account"], item["day"], item.get("linked_id")) in linked_stock)
            elif kind in ("transfer", "split", "snapshot"):
                getattr(self, kind)(item)
            elif kind == "review":
                self.warn(item, item["reason"])
        for (account, category, symbol, currency), lots in self.lots.items():
            expiry = PositionTracker._parse_option_expiry(symbol) if category == "Options" else None
            if lots and expiry and expiry.isoformat() <= self.cutoff:
                self.warn(dict(day=expiry.isoformat(), account=account, asset_class=category,
                               symbol=symbol), "Option expiry passed without a closing statement row")

    def positions(self, events, mark_cutoff):
        for item in events:
            if item["kind"] == "mark" and item["day"] <= mark_cutoff:
                key = key_for(item)
                ids = self.instruments[key]
                identity = next(iter(ids)) if len(ids) == 1 else mark_key(item)
                self.marks[item["asset_class"], identity, item["currency"]].append(item)
        groups = defaultdict(list)
        for key, lots in self.lots.items():
            account, category, symbol, currency = key
            ids = self.instruments[key]
            identity = next(iter(ids)) if len(ids) == 1 else (account, symbol)
            mark_identity = next(iter(ids)) if len(ids) == 1 else (account.split(" / ", 1)[0], symbol)
            marks = self.marks[category, mark_identity, currency]
            marks = [m for m in marks if m["account"] == account or len(ids) == 1]
            mark = max(marks, key=lambda m: (m["day"], m.get("manual", False)), default=None)
            for lot in lots:
                if lot.quantity < EPSILON:
                    continue
                basis = None if lot.gross_per_unit is None else lot.gross_per_unit * lot.quantity
                fee = None if lot.fee_per_unit is None else lot.fee_per_unit * lot.quantity
                market = None
                if mark and lot.multiplier is not None:
                    market = lot.side * lot.quantity * mark["price"] * lot.multiplier
                item = dict(account=account, asset_class=category, symbol=symbol, currency=currency,
                            quantity=lot.quantity, side="Short" if lot.side < 0 else "Long",
                            opened=lot.opened, opening_gross=basis, opening_fee=fee,
                            opening_fee_currency=lot.fee_currency or currency,
                            marked=mark["day"] if mark else None, price=mark["price"] if mark else None,
                            mark_source=("Manual" if mark.get("manual") else "Statement") if mark else None,
                            market=market, market_czk=self.convert(market, {"currency": currency},
                                                                   mark["day"] if mark else None),
                            status=(ASSUMED if lot.side > 0 and category == "Stocks" else REVIEW)
                            if lot.opened is None else "")
                opening, opening_czk = self.net(basis, fee, currency, lot.fee_currency, lot.opened)
                item["opening_czk"] = opening_czk
                item["pl"] = total_known([opening, market])
                item["czk"] = total_known([opening_czk, item["market_czk"]])
                groups[category, identity, currency, lot.side].append(item)
        return [dict(symbol=lots[0]["symbol"], asset_class=category, currency=currency,
                     side=lots[0]["side"], quantity=sum(lot["quantity"] for lot in lots),
                     pl=total_known(lot["pl"] for lot in lots),
                     czk=total_known(lot["czk"] for lot in lots), lots=lots)
                for (category, _, currency, _), lots in groups.items()]
