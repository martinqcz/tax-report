import base64
import csv
import io
import json
import tempfile
import threading
import unittest
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from webapp.__main__ import Application, Handler
from webapp.portfolio import ASSUMED, EXEMPT, TAXABLE, older_than_three_years
from webapp.reports import ExchangeRates, build_report


def ib(*rows, start="January 1, 2025", end="December 31, 2025", account="U100"):
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerows([
        ["Statement", "Data", "Period", f"{start} - {end}"],
        ["Account Information", "Data", "Account", account],
        ["Trades", "Header", "DataDiscriminator", "Asset Category", "Currency", "Symbol",
         "Date/Time", "Quantity", "T. Price", "C. Price", "Proceeds", "Comm/Fee", "Basis",
         "Realized P/L", "MTM P/L", "Code", "Trade ID"],
        ["Open Positions", "Header", "DataDiscriminator", "Asset Category", "Currency", "Symbol",
         "Quantity", "Mult", "Cost Price", "Cost Basis", "Close Price"],
        *rows,
    ])
    return stream.getvalue()


def trade(symbol, day, quantity, price, code, ident, fee=-1, options=False, currency="USD"):
    multiplier = 100 if options else 1
    category = "Equity and Index Options" if options else "Stocks"
    return ["Trades", "Data", "Order", category, currency, symbol, day, quantity, price, "",
            -quantity * price * multiplier, fee, "", "", "", code, ident]


FIO = ("Datum obchodu;Směr;Symbol;Cena;Počet;Měna;CZK;fee;USD;fee;EUR;fee;Text\n"
       "02.01.2025 15:10;Nákup;FIOX;100;2;CZK;-202;-2;;;;;\n"
       "10.03.2025 12:00;Prodej;FIOX;80;2;CZK;158;-2;;;;;\n")


def fake_daily(currency, day):
    return {"USD": 20 if day.year == 2024 else 25, "CZK": 1}[currency]


class WebWorkflowTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "web.sqlite3")
        server = HTTPServer(("127.0.0.1", 0), Handler)
        server.app = self.app
        self.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        stub = patch("webapp.reports.get_daily_rate", side_effect=fake_daily)
        self.addCleanup(stub.stop)
        stub.start()

    def get(self, route):
        with urlopen(self.url + route, timeout=5) as response:
            payload = response.read()
            return json.loads(payload) if response.headers.get_content_type() == "application/json" else payload

    def post(self, route, **body):
        request = Request(self.url + route, data=json.dumps(body).encode(),
                          headers={"X-Tax-Report": "local", "Content-Type": "application/json"})
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def upload(self, filename, content, account="", profile=1):
        content = content.encode() if isinstance(content, str) else content
        return self.post("/uploads", filename=filename, account=account, profile=profile,
                         content=base64.b64encode(content).decode())

    def test_positions_tax_lots_cross_year_shorts_and_marks(self):
        self.assertIn(b"Tax Report", self.get("/"))
        self.upload("history.csv", ib(
            trade("OLD", "2021-06-01", 2, 10, "O", "old"),
            trade("ABC", "2024-12-01", 10, 10, "O", "buy"),
            start="January 1, 2021", end="December 31, 2024",
        ))
        short = trade("SHORT", "2025-12-20", -3, 10, "O", "short")
        self.upload("activity.csv", ib(
            trade("OLD", "2025-01-03", -2, 15, "C", "old-sale"),
            trade("UNKNOWN", "2025-01-04", -2, 15, "C", "unknown"),
            trade("ABC", "2025-02-01", -4, 15, "C", "sell", fee=-2),
            trade("CALL 20MAR26 10 C", "2025-03-01", 1, 1, "O", "opt", options=True),
            trade("CALL 20MAR26 10 C", "2025-10-01", -1, 0, "C;Ep", "expiry", options=True, fee=0),
            short,
            ["Open Positions", "Data", "Summary", "Stocks", "USD", "ABC", 6, 1, "", "", 14],
            ["Open Positions", "Data", "Summary", "Stocks", "USD", "SHORT", -3, 1, "", "", 8],
        ))
        self.upload("fio.csv", FIO.encode("cp1250"), "Family")
        self.upload("overlap.csv", ib(short, start="December 20, 2025"))
        self.upload("cover.csv", ib(trade("SHORT", "2026-01-02", 3, 6, "C", "cover"),
                                    start="January 1, 2026", end="January 31, 2026"))
        daily = self.get("/report?year=2025")
        closed = {group[0]["symbol"]: group[0] for group in daily["closed"]}
        self.assertEqual(closed["OLD"]["status"], EXEMPT)
        self.assertEqual(closed["UNKNOWN"]["status"], ASSUMED)
        self.assertIsNone(closed["UNKNOWN"]["pl"])
        self.assertEqual(closed["UNKNOWN"]["closing_gross"], 30)
        self.assertEqual(closed["ABC"]["status"], TAXABLE)
        self.assertAlmostEqual(closed["ABC"]["pl"], 17.6)
        self.assertAlmostEqual(closed["ABC"]["czk"], 642)
        self.assertEqual(closed["FIOX"]["pl"], -44)
        self.assertEqual(closed["CALL 20MAR26 10 C"]["pl"], -101)
        self.assertEqual(len(daily["short_flows"]), 1)
        self.assertEqual(daily["short_flows"][0]["amount"], 29)
        self.assertEqual(daily["short_positions"][0]["symbol"], "SHORT")
        self.assertEqual(daily["short_positions"][0]["pl"], 5)
        self.assertAlmostEqual(daily["taxable_czk"], 1323)
        self.assertIsNone(next((p for p in daily["positions"] if p["symbol"] == "SHORT"), None))
        self.assertEqual(daily["positions"][0]["lots"][0]["quantity"], 6)
        annual = self.get("/report?year=2025&mode=annual")
        annual_abc = next(group[0] for group in annual["closed"] if group[0]["symbol"] == "ABC")
        self.assertAlmostEqual(annual_abc["czk"], 58 * 21.84 - 40.4 * 23.28)
        self.assertEqual(set(annual["sources"]), {"2021", "2024", "2025"})
        csv_text = self.get("/tax.csv?year=2025").decode("utf-8-sig")
        self.assertIn("Short opening proceeds", csv_text)
        self.assertIn("Assumed exempt", csv_text)
        self.post("/mark", account="IB / U100", asset_class="Stocks", symbol="ABC", currency="USD",
                  price=20, day="2026-01-03")
        position = self.get("/report?year=2025")["positions"][0]
        self.assertAlmostEqual(position["pl"], 59.4)
        self.assertEqual(position["lots"][0]["marked"], "2026-01-03")
        next_year = self.get("/report?year=2026&mode=annual")
        self.assertEqual(next_year["short_flows"][0]["amount"], -19)
        self.assertEqual(next_year["short_positions"], [])
        self.assertIn(["USD", "2026"], next_year["missing_rates"])
        self.assertTrue(next_year["incomplete"])

    def test_conflict_rebuild_and_profile_isolation(self):
        purchase = trade("ABC", "2025-02-02", 1, 10, "O", "buy")
        self.upload("orders.csv", ib(purchase))
        self.assertFalse(self.upload("duplicate.csv", ib(purchase))["saved"])
        changed = trade("ABC", "2025-02-02", 1, 20, "O", "buy")
        self.upload("revision.csv", ib(changed))
        self.upload("overlap.csv", ib(purchase, start="February 1, 2025"))
        report = self.get("/report?year=2025")
        self.assertTrue(report["incomplete"])
        self.assertEqual(report["positions"], [])
        conflict = self.get("/report?metadata=1")["conflicts"][0]
        variant = next(v for v in conflict["variants"] if v["event"]["price"] == 10)
        self.assertEqual(variant["files"], ["orders.csv", "overlap.csv"])
        self.post("/resolve", id=conflict["id"], selection=variant["id"])
        self.assertEqual(self.get("/report?year=2025")["positions"][0]["quantity"], 1)
        new_profile = self.post("/profiles", name="Second")["id"]
        self.assertEqual(self.get(f"/report?profile={new_profile}")["positions"], [])
        state = self.get("/state")
        self.post("/remove-upload", id=state["uploads"][0]["id"])
        self.assertEqual(self.get("/report?year=2025")["positions"][0]["quantity"], 1)
        self.post("/resolve", id=conflict["id"], selection="exclude")
        self.assertEqual(self.get("/report?year=2025")["positions"], [])
        with self.assertRaises(HTTPError) as malformed:
            self.upload("invalid.csv", "not a statement", "Sample")
        self.assertEqual(malformed.exception.code, 400)
        malformed.exception.close()
        self.assertEqual(len(self.get("/state")["uploads"]), 2)

    def test_transfer_split_anniversary_and_unknown_snapshot(self):
        self.assertFalse(older_than_three_years("2020-02-29", "2023-02-28"))
        self.assertTrue(older_than_three_years("2020-02-29", "2023-03-01"))
        self.upload("origin.csv", ib(
            trade("ABC", "2022-05-01", 2, 10, "O", "buy"),
            ["Corporate Actions", "Data", "Stocks", "USD", "2023-06-01", "",
             "ABC(US1234567890) Split 2 for 1", 2],
            ["Transfers", "Data", "Stocks", "USD", "ABC", "2024-05-01",
             "Internal", "Out", "", "U200", -4],
            start="January 1, 2022", end="December 31, 2024",
        ))
        self.upload("destination.csv", ib(
            ["Transfers", "Data", "Stocks", "USD", "ABC", "2024-05-01",
             "Internal", "In", "", "U100", 4],
            trade("ABC", "2025-05-01", -2, 15, "C", "sell"),
            ["Open Positions", "Data", "Summary", "Stocks", "USD", "ABC", 3, 1, "", "", 16],
            account="U200",
        ))
        report = self.get("/report?year=2025")
        closed = report["closed"][0][0]
        self.assertEqual(closed["opened"], "2022-05-01")
        self.assertEqual(closed["opening_gross"], -10)
        self.assertAlmostEqual(closed["opening_fee"], -0.5)
        self.assertEqual(closed["status"], TAXABLE)
        self.assertEqual(report["positions"][0]["quantity"], 3)
        self.assertEqual(report["positions"][0]["lots"][0]["status"], ASSUMED)


class PublishedRateTest(unittest.TestCase):
    def test_annual_unit_scaling(self):
        rates = ExchangeRates("annual")
        self.assertAlmostEqual(rates.convert(100, "JPY", "2025-01-01"), 14.59)
        self.assertEqual(rates.convert(1, "CZK", "2026-01-01"), 1)
        self.assertAlmostEqual(rates.convert(100, "TRY", "2024-01-01"), 70.48)
