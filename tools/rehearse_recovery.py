"""Disposable Pocketwise recovery rehearsal. Run with the app's dependencies installed.
Usage: python tools/rehearse_recovery.py (from a patched Pocketwise checkout).
Creates synthetic profiles in a new temporary directory only; never opens your database.
"""
from __future__ import annotations
from contextlib import closing, contextmanager
from datetime import date
from http.cookiejar import CookieJar
from html.parser import HTMLParser
import csv
import io
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler

class Inputs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = {}
    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "input" and attr.get("name"):
            self.values[attr["name"]] = attr.get("value", "")

def inputs(html):
    parser = Inputs()
    parser.feed(html)
    return parser.values

@contextmanager
def service(repo, database):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
    env = {**os.environ, "EXPENSE_DB_PATH": str(database), "EXPENSE_BIND_HOST": "127.0.0.1", "EXPENSE_PORT": str(port)}
    proc = subprocess.Popen([sys.executable, str(repo / "termux/run-web.py")], cwd=repo, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    def fetch(path, data=None):
        body = None if data is None else urlencode(data).encode()
        with client.open(url + path, data=body, timeout=5) as response:
            assert response.status == 200
            return response.read().decode()
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError(proc.stderr.read())
            try:
                if json.loads(fetch("/health")).get("service") == "expense-manager":
                    break
            except (URLError, OSError):
                pass
            time.sleep(0.05)
        else:
            raise TimeoutError("Could not start the isolated Pocketwise service")
        yield fetch, url
    finally:
        proc.terminate()
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stderr.close()

def form(fetch, path, data, result, from_page=None):
    page = fetch(from_page or path)
    body = {**data, "csrf_token": inputs(page)["csrf_token"]}
    html = fetch(path, body)
    assert result in html, (path, result)

def category(html, name):
    return re.search(r'<option value="(\d+)" data-kind="[^"]+"[^>]*>' + re.escape(name) + r'</option>', html)[1]

def rows(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        tables = [t for (t,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {t: db.execute('SELECT * FROM "' + t.replace('"','""') + '" ORDER BY rowid').fetchall() for t in tables}

def snapshot(source, dest):
    # Exclusive creation: the fixture can never overwrite an existing file.
    with dest.open("xb"):
        pass
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(dest)) as dst:
            src.backup(dst)
            # Finish with one portable file and no companion WAL needed.
            assert dst.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)

def run(repo):
    today = date.today().isoformat()
    with tempfile.TemporaryDirectory(prefix="pocketwise-synthetic-") as tmp:
        tmp = Path(tmp)
        live, backup, restored = [tmp / n for n in ("source.sqlite3", "backup.sqlite3", "restored.sqlite3")]
        with service(repo, live) as (f, url):
            dashboard = f("/")
            assert "Pocketwise" in dashboard
            links = re.findall(r'<a [^>]*href="(/export\.csv)"[^>]*>Transactions CSV</a>', dashboard)
            assert len(links) == 2, "Both desktop and mobile export links must describe the CSV."
            tx = f("/transactions")
            food, salary = category(tx, "Food"), category(tx, "Salary")
            # Hold a read transaction so subsequent committed writes remain in a real WAL.
            with closing(sqlite3.connect(live.as_uri() + "?mode=ro", uri=True)) as reader:
                reader.execute("BEGIN")
                assert reader.execute("SELECT count(*) FROM transactions").fetchone() == (0,)
                form(f, "/transactions", dict(kind="income", amount="150.00", merchant="Demo payroll", occurred_on=today, category_id=salary), "Transaction saved.")
                form(f, "/transactions", dict(kind="expense", amount="5.47", merchant="Demo groceries", occurred_on=today, category_id=food), "Transaction saved.")
                form(f, "/budgets", dict(month=today[:7], amount="27.31", category_id=food), "Budget updated.")
                form(f, "/recurring", dict(kind="expense", amount="12.13", merchant="Demo schedule", next_due=today, cadence="weekly", category_id=food), "Recurring entry saved.")
                form(f, "/debts", dict(lender="Demo lender", balance="80.19", debt_type="loan", apr="3.10", minimum_payment="4.05", due_day="10"), "Debt added.")
                form(f, "/debts/1/pay", dict(amount="14.06", paid_on=today), "Payment to Demo lender recorded.", "/debts")
                form(f, "/debts/strategy", dict(strategy="snowball"), "Payoff strategy updated.", "/debts")
                plan = inputs(f("/plan"))
                plan.update({"deposit_goal": "23456.78", "uk_nation": "Demo region"})
                form(f, "/plan", plan, "Home plan updated")
                csv_dump = f(links[0])
                data = list(csv.DictReader(io.StringIO(csv_dump)))
                assert sorted(x["merchant"] for x in data) == ["Debt payment · Demo lender", "Demo groceries", "Demo payroll"]
                assert "Demo schedule" not in csv_dump and "Demo region" not in csv_dump
                expected = rows(live)
                required = {"categories", "transactions", "budgets", "debts", "debt_payments", "recurring_entries", "app_settings"}
                assert required <= expected.keys() and all(expected[t] for t in required)
                assert Path(str(live)+"-wal").stat().st_size > 32
                snapshot(live, backup)
                assert rows(backup) == expected
        # Recover under a new path, in a new process, with a fresh session cookie.
        snapshot(backup, restored)
        with service(repo, restored) as (f, url):
            assert rows(restored) == expected
            assert "Demo groceries" in f("/transactions")
            assert "£27.31" in f("/budgets") and "Demo schedule" in f("/recurring")
            debts = f("/debts")
            assert "£66.13" in debts and "£14.06 paid" in debts
            restored_plan = inputs(f("/plan"))
            assert restored_plan["deposit_goal"] == "23456.78" and restored_plan["uk_nation"] == "Demo region"
            assert f("/export.csv") == csv_dump
            # A real Undo tests that the transaction/repayment relationship is usable.
            form(f, "/debt-payments/1/delete", {}, "Debt payment undone", "/debts")
            assert "£80.19" in f("/debts")
            assert len(rows(restored)["transactions"]) == 2
            assert rows(backup) == rows(live) == expected
        print("PASS: running Pocketwise exported 3 transaction rows; online SQLite backup captured committed WAL data.")
        print(f"PASS: fresh service restored all {len(expected)} tables exactly, financial pages and CSV matched, undo worked only in the restored profile.")
        print("Matched row counts:", {k:len(v) for k,v in expected.items()})

if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so all rehearsal checks are active.")
    run(Path(__file__).resolve().parents[1])
