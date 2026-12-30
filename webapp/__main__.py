"""Run with python -m webapp."""

import argparse
import base64
import hashlib
import json
import math
import mimetypes
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from webapp.imports import normalize, reconcile
from webapp.reports import build_report, tax_csv

ROOT = Path(__file__).parent
STATIC = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}
MAX_UPLOAD = 20 * 1024 * 1024
SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS uploads (
    id INTEGER PRIMARY KEY, profile INTEGER NOT NULL REFERENCES profiles(id),
    filename TEXT NOT NULL, account_hint TEXT NOT NULL, digest TEXT NOT NULL,
    parsed TEXT NOT NULL, content BLOB NOT NULL,
    UNIQUE (profile, account_hint, digest)
);
CREATE TABLE IF NOT EXISTS marks (
    profile INTEGER NOT NULL REFERENCES profiles(id),
    account TEXT NOT NULL, asset_class TEXT NOT NULL, symbol TEXT NOT NULL,
    currency TEXT NOT NULL, day TEXT NOT NULL, price REAL NOT NULL,
    PRIMARY KEY (profile, account, asset_class, symbol, currency, day)
);
CREATE TABLE IF NOT EXISTS resolutions (
    profile INTEGER NOT NULL REFERENCES profiles(id), conflict TEXT NOT NULL,
    selection TEXT NOT NULL, PRIMARY KEY (profile, conflict)
);
INSERT OR IGNORE INTO profiles (id, name) VALUES (1, 'Personal');
"""


class Application:
    def __init__(self, path, report_builder=build_report):
        self.path = Path(path)
        self.report_builder = report_builder
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.database() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def database(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    @staticmethod
    def uploads(db, profile):
        return [dict(json.loads(row["parsed"]), id=row["id"], filename=row["filename"])
                for row in db.execute("SELECT id, filename, parsed FROM uploads WHERE profile=? ORDER BY id", (profile,))]

    @staticmethod
    def resolutions(db, profile):
        return dict(db.execute("SELECT conflict, selection FROM resolutions WHERE profile=?", (profile,)))

    def state(self, profile):
        with self.database() as db:
            profiles = [dict(row) for row in db.execute("SELECT * FROM profiles ORDER BY id")]
            uploads = self.uploads(db, profile)
        accounts = sorted({account for item in uploads for account in item["accounts"]})
        return dict(profiles=profiles, accounts=accounts,
                    uploads=[{key: value for key, value in item.items() if key != "events"} for item in uploads])

    def conflicts(self, profile):
        with self.database() as db:
            _, conflicts = reconcile(self.uploads(db, profile), self.resolutions(db, profile))
        return {"conflicts": conflicts}

    def report(self, profile, year, mode):
        if mode not in ("daily", "annual"):
            raise ValueError("Choose a supported exchange rate method")
        with self.database() as db:
            uploads = self.uploads(db, profile)
            marks = [dict(row, kind="mark", manual=True) for row in
                     db.execute("SELECT * FROM marks WHERE profile=?", (profile,))]
            resolutions = self.resolutions(db, profile)
        return self.report_builder(uploads, marks, resolutions, year, mode)

    def update(self, action, body):
        profile = int(body.get("profile", 1))
        with self.database() as db:
            if not db.execute("SELECT 1 FROM profiles WHERE id=?", (profile,)).fetchone():
                raise ValueError("Taxpayer profile does not exist")
            if action == "/profiles":
                name = body["name"].strip()
                if not name or len(name) > 80:
                    raise ValueError("Enter a profile name of up to 80 characters")
                try:
                    cursor = db.execute("INSERT INTO profiles (name) VALUES (?)", (name,))
                except sqlite3.IntegrityError as exc:
                    raise ValueError("This profile name already exists") from exc
                return dict(id=cursor.lastrowid)
            if action == "/uploads":
                filename = Path(body["filename"]).name
                account = body.get("account", "").strip()
                content = base64.b64decode(body["content"], validate=True)
                if not filename.lower().endswith(".csv") or not content:
                    raise ValueError("Choose a non-empty CSV file")
                if len(content) > MAX_UPLOAD or len(account) > 100:
                    raise ValueError("File or account name exceeds the upload limit")
                try:
                    parsed = normalize(filename, content, account)
                except (IndexError, OverflowError) as exc:
                    raise ValueError("Incomplete or malformed broker statement") from exc
                digest = hashlib.sha256(content).hexdigest()
                scope = json.dumps(parsed["accounts"])
                cursor = db.execute(
                    "INSERT OR IGNORE INTO uploads (profile, filename, account_hint, digest, parsed, content) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (profile, filename, scope, digest, json.dumps(parsed), content),
                )
                return dict(saved=bool(cursor.rowcount))
            if action == "/remove-upload":
                db.execute("DELETE FROM uploads WHERE profile=? AND id=?", (profile, int(body["id"])))
                return {}
            if action == "/mark":
                self.save_mark(db, profile, body)
                return {}
            if action == "/resolve":
                self.resolve(db, profile, body)
                return {}
        raise ValueError("Unknown action")

    def save_mark(self, db, profile, body):
        category, account, symbol, currency = (body[field] for field in
                                                ("asset_class", "account", "symbol", "currency"))
        day = date.fromisoformat(body["day"])
        price = float(body["price"])
        if day > date.today() or not math.isfinite(price) or price < 0:
            raise ValueError("Enter a nonnegative price and a date on or before today")
        uploads = self.uploads(db, profile)
        if not any((item["asset_class"], item["account"], item["symbol"], item["currency"]) ==
                   (category, account, symbol, currency) for upload in uploads for item in upload["events"]):
            raise ValueError("Instrument is missing from this profile's uploads")
        db.execute("""INSERT INTO marks VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT DO UPDATE SET price=excluded.price""",
                   (profile, account, category, symbol, currency, day.isoformat(), price))

    def resolve(self, db, profile, body):
        key, selection = body["id"], body["selection"]
        _, conflicts = reconcile(self.uploads(db, profile), self.resolutions(db, profile))
        conflict = next((item for item in conflicts if item["id"] == key), None)
        if conflict is None or selection not in ["", "exclude"] + [v["id"] for v in conflict["variants"]]:
            raise ValueError("Conflict or selection is no longer available")
        if selection:
            db.execute("INSERT INTO resolutions VALUES (?, ?, ?) ON CONFLICT DO UPDATE SET selection=excluded.selection",
                       (profile, key, selection))
        else:
            db.execute("DELETE FROM resolutions WHERE profile=? AND conflict=?", (profile, key))


class Handler(BaseHTTPRequestHandler):
    def send_content(self, content, content_type, status=200, attachment=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if attachment:
            self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, result, status=200):
        self.send_content(json.dumps(result, allow_nan=False).encode(), "application/json", status)

    def local_request(self):
        return self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}",
                                            f"localhost:{self.server.server_port}")

    def do_GET(self):
        if not self.local_request():
            self.send_json({"error": "Use the localhost address"}, 403)
            return
        target = urlsplit(self.path)
        if target.path in STATIC:
            path = ROOT / STATIC[target.path]
            self.send_content(path.read_bytes(), mimetypes.guess_type(path)[0] + "; charset=utf-8")
            return
        args = parse_qs(target.query)
        try:
            profile = int(args.get("profile", [1])[0])
            if target.path == "/state":
                self.send_json(self.server.app.state(profile))
            elif target.path == "/report" and "metadata" in args:
                self.send_json(self.server.app.conflicts(profile))
            elif target.path in ("/report", "/tax.csv"):
                year = int(args["year"][0]) if "year" in args else None
                mode = args.get("mode", ["daily"])[0]
                report = self.server.app.report(profile, year, mode)
                if target.path == "/tax.csv":
                    self.send_content(tax_csv(report).encode("utf-8-sig"), "text/csv; charset=utf-8",
                                      attachment=f'tax-{report["year"]}-{mode}.csv')
                else:
                    self.send_json(report)
            else:
                self.send_json({"error": "Page not found"}, 404)
        except (ValueError, KeyError) as exc:
            self.send_json({"error": str(exc)}, 400)

    def do_POST(self):
        if not self.local_request() or self.headers.get("X-Tax-Report") != "local":
            self.send_json({"error": "Request must come from the local application"}, 403)
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= MAX_UPLOAD * 4 // 3 + 1024:
                raise ValueError("Request exceeds the upload limit")
            body = json.loads(self.rfile.read(size))
            self.send_json(self.server.app.update(self.path, body))
        except (TypeError, ValueError, KeyError) as exc:
            self.send_json({"error": str(exc)}, 400)

    def log_message(self, format, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description="Run the local broker statement web app")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", type=Path, default=Path.home() / ".tax-report" / "web.sqlite3")
    args = parser.parse_args()
    os.umask(0o077)
    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.app = Application(args.db)
        print(f"Tax Report is available at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
