"""Interactive Brokers CSV statement parser."""

from collections import Counter
import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time


@dataclass
class Trade:
    asset_category: str  # "Stocks" or "Equity and Index Options"
    currency: str
    symbol: str
    date: date
    quantity: float  # positive = buy, negative = sell
    price: float
    proceeds: float
    commission: float
    realized_pl: float
    code: str  # O=Open, C=Close, Ep=Expired, P=Partial
    execution_time: time | None = None
    account: str = ""
    trade_id: str = ""
    multiplier: float | None = None
    linked_id: str = ""
    instrument_id: str = ""
    commission_currency: str = ""

    def match_key(self):
        return (self.asset_category, self.currency, self.symbol, self.date,
                self.execution_time, self.quantity, self.price, self.code)


@dataclass
class Dividend:
    currency: str
    date: date
    symbol: str
    description: str
    amount: float
    country: str  # derived from ISIN or description


@dataclass
class WithholdingTax:
    currency: str
    date: date
    symbol: str
    description: str
    amount: float  # negative value
    country: str


@dataclass
class Transfer:
    asset_category: str
    currency: str
    symbol: str
    date: date
    direction: str  # "In" or "Out"
    from_account: str
    quantity: float
    account: str = ""


@dataclass
class CorporateAction:
    asset_category: str
    currency: str
    symbol: str
    date: date
    description: str
    quantity: float  # shares added (positive) or removed (negative)
    action_type: str  # "split", "spinoff", "merger", "other"
    account: str = ""
    split_ratio: tuple[int, int] | None = None  # (new, old) e.g., (20, 1) for 20:1


@dataclass
class IBStatement:
    account: str = ""
    account_alias: str = ""
    base_currency: str = "USD"
    trades: list[Trade] = field(default_factory=list)
    dividends: list[Dividend] = field(default_factory=list)
    withholding_taxes: list[WithholdingTax] = field(default_factory=list)
    transfers: list[Transfer] = field(default_factory=list)
    corporate_actions: list[CorporateAction] = field(default_factory=list)
    period_end: date | None = None
    period_start: date | None = None
    marks: list[dict] = field(default_factory=list)
    snapshots: list[dict] = field(default_factory=list)

    def merge(self, other: "IBStatement") -> None:
        """Merge another statement into this one, skipping duplicate entries."""
        if other.period_end and (not self.period_end or other.period_end > self.period_end):
            self.period_end = other.period_end

        # Match occurrences one for one across statements. Multiple identical
        # orders in a single statement can be legitimate, even in the same second.
        unmatched = Counter(t.match_key() for t in self.trades)
        for trade in other.trades:
            key = trade.match_key()
            if unmatched[key]:
                unmatched[key] -= 1
            else:
                self.trades.append(trade)

        div_keys = {(d.symbol, d.date, d.amount, d.currency) for d in self.dividends}
        for d in other.dividends:
            key = (d.symbol, d.date, d.amount, d.currency)
            if key not in div_keys:
                self.dividends.append(d)
                div_keys.add(key)

        wht_keys = {(w.symbol, w.date, w.amount, w.currency) for w in self.withholding_taxes}
        for w in other.withholding_taxes:
            key = (w.symbol, w.date, w.amount, w.currency)
            if key not in wht_keys:
                self.withholding_taxes.append(w)
                wht_keys.add(key)

        xfer_keys = {(x.symbol, x.date, x.quantity, x.direction) for x in self.transfers}
        for x in other.transfers:
            key = (x.symbol, x.date, x.quantity, x.direction)
            if key not in xfer_keys:
                self.transfers.append(x)
                xfer_keys.add(key)

        ca_keys = {(c.symbol, c.date, c.quantity, c.action_type) for c in self.corporate_actions}
        for c in other.corporate_actions:
            key = (c.symbol, c.date, c.quantity, c.action_type)
            if key not in ca_keys:
                self.corporate_actions.append(c)
                ca_keys.add(key)


def _parse_date(date_str: str) -> date:
    """Parse IB date format like '2025-06-20, 13:22:48' or '2025-06-20'."""
    date_str = date_str.strip().strip('"')
    if "," in date_str:
        return datetime.strptime(date_str.split(",")[0], "%Y-%m-%d").date()
    return datetime.strptime(date_str, "%Y-%m-%d").date()


def _extract_country_from_tax_desc(desc: str) -> str:
    """Extract country code from withholding tax description like '... - US Tax'."""
    match = re.search(r"- (\w+) Tax", desc)
    if match:
        return match.group(1)
    return "Unknown"


def _extract_symbol_from_dividend_desc(desc: str) -> str:
    """Extract symbol from dividend description like 'CSCO(US17275R1023) Cash Dividend...'"""
    match = re.match(r"(\w[\w.]*)\(", desc)
    if match:
        return match.group(1)
    return ""


def _extract_country_from_isin(desc: str) -> str:
    """Extract country from ISIN in description like 'CSCO(US17275R1023)'."""
    match = re.search(r"\(([A-Z]{2})\w+\)", desc)
    if match:
        isin_country = match.group(1)
        mapping = {
            "US": "US",
            "NL": "NL",
            "DE": "DE",
            "TW": "TW",
            "JP": "JP",
            "CN": "CN",
            "IE": "IE",
            "CA": "CA",
        }
        return mapping.get(isin_country, isin_country)
    # Numeric ISIN (e.g., Ford bonus dividends) - assume US
    if re.search(r"\(\d+\)", desc):
        return "US"
    # Check for NRA Withholding Exempt (foreign stocks listed as US ADRs)
    if "NRA Withholding Exempt" in desc:
        symbol = _extract_symbol_from_dividend_desc(desc)
        adr_mapping = {"TSM": "TW", "TM": "JP"}
        return adr_mapping.get(symbol, "US")
    return "Unknown"


def _safe_float(val: str) -> float:
    """Parse float, handling commas in numbers and empty strings."""
    val = val.strip().strip('"').replace(",", "")
    if not val or val == "--":
        return 0.0
    return float(val)


def _parse_split_ratio(desc: str) -> tuple[int, int] | None:
    """Parse split ratio from description like 'Split 20 for 1'."""
    match = re.search(r"Split\s+(\d+)\s+for\s+(\d+)", desc)
    if match:
        return (int(match.group(1)), int(match.group(2)))
    return None


def _classify_corporate_action(desc: str) -> str:
    """Classify a corporate action description."""
    if "Split" in desc:
        return "split"
    if "Spinoff" in desc:
        return "spinoff"
    if "Merged" in desc or "Acquisition" in desc:
        return "merger"
    return "other"


def parse_ib_csv(filepath: str, *, portfolio: bool = False) -> IBStatement:
    """Parse an Interactive Brokers activity statement CSV file."""
    stmt = IBStatement()

    with open(filepath, "r", encoding="utf-8-sig") as f:
        content = f.read()

    reader = csv.reader(io.StringIO(content))

    # Track column layout per section to handle the extra "Account" column
    # that appears in consolidated statements (2021)
    trades_has_account_col = False
    transfers_has_account_col = False
    dividends_has_account_col = False
    whtax_has_account_col = False
    corp_actions_has_account_col = False

    headers = {}
    instrument_details = {}

    for row in reader:
        if len(row) < 3:
            continue

        section = row[0]
        row_type = row[1]

        if row[:3] == ["Statement", "Data", "Period"] and len(row) > 3:
            end = row[3].split(" - ")[-1].strip()
            try:
                stmt.period_end = datetime.strptime(end, "%B %d, %Y").date()
                start = row[3].split(" - ")[0].strip()
                stmt.period_start = datetime.strptime(start, "%B %d, %Y").date()
            except ValueError:
                pass  # Unknown statement format, use the report's year-end fallback.

        # Account info
        if section == "Account Information" and row_type == "Data":
            field_name = row[2]
            field_value = row[3] if len(row) > 3 else ""
            if field_name == "Account":
                # Remove "(Custom Consolidated)" suffix
                stmt.account = field_value.split(" ")[0] if field_value else ""
            elif field_name == "Account Alias":
                stmt.account_alias = field_value
            elif field_name == "Base Currency":
                stmt.base_currency = field_value

        # Section headers - detect column layout
        elif row_type == "Header":
            headers[section] = row
            if section == "Trades":
                trades_has_account_col = "Account" in row
            elif section == "Transfers":
                transfers_has_account_col = "Account" in row
            elif section == "Dividends":
                dividends_has_account_col = "Account" in row
            elif section == "Withholding Tax":
                whtax_has_account_col = "Account" in row
            elif section == "Corporate Actions":
                corp_actions_has_account_col = "Account" in row

        elif portfolio and section == "Financial Instrument Information" and row_type == "Data":
            values = dict(zip(headers.get(section, []), row))
            category = values.get("Asset Category")
            symbol = values.get("Symbol")
            security_id = values.get("Security ID", "")
            isin = security_id if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{10}", security_id) else ""
            conid = values.get("Conid", "")
            multiplier = _safe_float(values.get("Multiplier") or "")
            if category and symbol:
                instrument_details[category, symbol] = (isin or conid, multiplier)

        elif portfolio and section == "Open Positions" and row_type == "Data":
            values = dict(zip(headers.get(section, []), row))
            if row[2] == "Summary":
                categories = {"Stocks": "Stocks", "Equity and Index Options": "Options"}
                asset_class = categories.get(values.get("Asset Category"))
                if asset_class and values.get("Symbol"):
                    position = dict(asset_class=asset_class, symbol=values["Symbol"],
                                    currency=values["Currency"], account=values.get("Account", ""),
                                    instrument=values.get("ISIN") or values.get("Conid") or "")
                    if values.get("Quantity") not in ("", None, "--"):
                        stmt.snapshots.append(dict(position, quantity=_safe_float(values["Quantity"]),
                                                   multiplier=_safe_float(values.get("Mult") or "1")))
                    if values.get("Close Price") not in ("", None, "--"):
                        stmt.marks.append(dict(position, price=_safe_float(values["Close Price"])))

        # Trades data
        elif section == "Trades" and row_type == "Data" and len(row) > 3:
            discriminator = row[2]
            if discriminator != "Order":
                continue

            asset_category = row[3]
            if asset_category not in ("Stocks", "Equity and Index Options"):
                continue

            currency = row[4]

            # Adjust column indices based on whether there's an Account column
            offset = 1 if trades_has_account_col else 0
            symbol = row[5 + offset]
            date_str = row[6 + offset]
            clock = date_str.partition(",")[2].strip()
            quantity = _safe_float(row[7 + offset])
            price = _safe_float(row[8 + offset])
            proceeds = _safe_float(row[10 + offset])
            commission = _safe_float(row[11 + offset])
            realized_pl = _safe_float(row[13 + offset]) if len(row) > 13 + offset else 0.0
            code = row[15 + offset].strip() if len(row) > 15 + offset else ""

            values = dict(zip(headers.get(section, []), row))
            if portfolio:
                for value in (row[7 + offset], row[8 + offset], row[10 + offset], row[11 + offset]):
                    if value.strip() not in ("", "--"):
                        float(value.replace(",", ""))
            stmt.trades.append(Trade(
                asset_category=asset_category,
                currency=currency,
                symbol=symbol,
                date=_parse_date(date_str),
                quantity=quantity,
                price=price,
                proceeds=proceeds,
                commission=commission,
                realized_pl=realized_pl,
                code=code,
                execution_time=time.fromisoformat(clock) if clock else None,
                account=values.get("Account", ""),
                trade_id=(values.get("Trade ID") or values.get("Transaction ID") or ""),
                linked_id=values.get("Related Trade ID", ""),
                multiplier=_safe_float(values.get("Mult") or values.get("Multiplier") or "") or None,
                instrument_id=values.get("ISIN") or values.get("Conid") or "",
                commission_currency=(headers[section][11 + offset].removeprefix("Comm in ")
                                     if len(headers.get(section, [])) > 11 + offset
                                     and headers[section][11 + offset].startswith("Comm in ") else currency),
            ))

        # Dividends
        elif section == "Dividends" and row_type == "Data":
            currency = row[2]
            if currency in ("Total", "Total in USD", "Total Dividends in USD"):
                continue
            d_offset = 1 if dividends_has_account_col else 0
            date_str = row[3 + d_offset]
            description = row[4 + d_offset]
            amount = _safe_float(row[5 + d_offset])

            symbol = _extract_symbol_from_dividend_desc(description)
            country = _extract_country_from_isin(description)

            stmt.dividends.append(Dividend(
                currency=currency,
                date=_parse_date(date_str),
                symbol=symbol,
                description=description,
                amount=amount,
                country=country,
            ))

        # Withholding Tax
        elif section == "Withholding Tax" and row_type == "Data":
            currency = row[2]
            if currency in ("Total", "Total in USD", "Total Withholding Tax in USD"):
                continue
            w_offset = 1 if whtax_has_account_col else 0
            date_str = row[3 + w_offset]
            description = row[4 + w_offset]
            amount = _safe_float(row[5 + w_offset])

            symbol = _extract_symbol_from_dividend_desc(description)
            country = _extract_country_from_tax_desc(description)

            stmt.withholding_taxes.append(WithholdingTax(
                currency=currency,
                date=_parse_date(date_str),
                symbol=symbol,
                description=description,
                amount=amount,
                country=country,
            ))

        # Transfers
        elif section == "Transfers" and row_type == "Data":
            asset_category = row[2]
            if asset_category.startswith("Total"):
                continue
            currency = row[3]
            t_offset = 1 if transfers_has_account_col else 0
            symbol = row[4 + t_offset]
            date_str = row[5 + t_offset]
            direction = row[7 + t_offset]  # "In" or "Out"
            xfer_account = row[9 + t_offset]
            quantity = _safe_float(row[10 + t_offset])

            stmt.transfers.append(Transfer(
                asset_category=asset_category,
                currency=currency,
                symbol=symbol,
                date=_parse_date(date_str),
                direction=direction,
                from_account=xfer_account,
                account=dict(zip(headers.get(section, []), row)).get("Account", ""),
                quantity=quantity,
            ))

        # Corporate Actions (splits, spinoffs, mergers)
        elif section == "Corporate Actions" and row_type == "Data":
            asset_category = row[2]
            if asset_category.startswith("Total"):
                continue
            currency = row[3]
            ca_offset = 1 if corp_actions_has_account_col else 0
            date_str = row[4 + ca_offset]
            description = row[6 + ca_offset] if len(row) > 6 + ca_offset else ""
            quantity = _safe_float(row[7 + ca_offset]) if len(row) > 7 + ca_offset else 0.0

            # Extract symbol from description like "NVDA(US67066G1040) Split 4 for 1 (NVDA, ...)"
            symbol = _extract_symbol_from_dividend_desc(description)
            action_type = _classify_corporate_action(description)
            split_ratio = _parse_split_ratio(description) if action_type == "split" else None

            if portfolio or (symbol and action_type in ("split", "spinoff")):
                stmt.corporate_actions.append(CorporateAction(
                    asset_category=asset_category,
                    currency=currency,
                    symbol=symbol,
                    date=_parse_date(date_str),
                    description=description,
                    quantity=quantity,
                    action_type=action_type,
                    account=dict(zip(headers.get(section, []), row)).get("Account", ""),
                    split_ratio=split_ratio,
                ))

    if portfolio:
        for trade in stmt.trades:
            identifier, multiplier = instrument_details.get((trade.asset_category, trade.symbol), ("", 0))
            trade.instrument_id = trade.instrument_id or identifier
            trade.multiplier = trade.multiplier or multiplier or None
        for position in stmt.marks + stmt.snapshots:
            category = "Stocks" if position["asset_class"] == "Stocks" else "Equity and Index Options"
            identifier, _ = instrument_details.get((category, position["symbol"]), ("", 0))
            position["instrument"] = position["instrument"] or identifier

    return stmt
