"""SQLite persistence for the top-up drill.

One cash account, a fixed basket of stocks, orders with an unfilled remainder,
trial snapshots and an append-only cash ledger.  All money is integer cents.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cash_cents INTEGER NOT NULL CHECK (cash_cents >= 0)
);

CREATE TABLE IF NOT EXISTS stocks (
    code TEXT PRIMARY KEY,
    held INTEGER NOT NULL CHECK (held >= 0),
    target INTEGER NOT NULL CHECK (target >= 0),
    lot_size INTEGER NOT NULL CHECK (lot_size > 0),
    price_cents INTEGER NOT NULL CHECK (price_cents > 0),
    sort_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL REFERENCES stocks(code),
    lots_total INTEGER NOT NULL CHECK (lots_total > 0),
    lots_remaining INTEGER NOT NULL CHECK (lots_remaining >= 0),
    lot_size INTEGER NOT NULL CHECK (lot_size > 0),
    price_cents INTEGER NOT NULL CHECK (price_cents > 0),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'FILLED', 'CANCELLED')),
    trial_token TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trials (
    token TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'ISSUED', 'REJECTED')),
    available_cents INTEGER NOT NULL,
    projected_json TEXT NOT NULL,
    lots_json TEXT NOT NULL,
    cost_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decision_note TEXT
);

CREATE TABLE IF NOT EXISTS issued_lists (
    signature TEXT PRIMARY KEY,
    trial_token TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    code TEXT,
    order_id INTEGER,
    lots INTEGER NOT NULL DEFAULT 0,
    cash_delta_cents INTEGER NOT NULL DEFAULT 0,
    lock_delta_cents INTEGER NOT NULL DEFAULT 0,
    cash_after_cents INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_code ON orders(code);
"""


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def connect(path):
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


@contextmanager
def snapshot(conn):
    """Consistent read view for the duration of a trial snapshot."""
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def init_db(path):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def seed_demo(conn):
    """Populate the synthetic sample exactly once."""
    row = conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()
    if row["n"]:
        return False
    stocks = [
        # code, held, target, lot, price cents
        ("510300", 2000, 3000, 100, 235),    # gap 10 lots
        ("510500", 1000, 1800, 100, 1860),   # gap 8 lots
        ("159915", 500, 1200, 100, 4520),    # gap 7 lots
        ("512880", 0, 600, 100, 308),        # gap 6 lots
        ("515180", 300, 800, 100, 1275),     # gap 5 lots
        ("512690", 200, 600, 100, 6840),     # gap 4 lots
        ("516160", 100, 400, 100, 560),      # gap 3 lots
        ("159949", 1000, 1200, 100, 2730),   # gap 2 lots
        ("512480", 900, 1000, 100, 990),     # gap 1 lot
        ("513100", 0, 1200, 100, 10850),     # gap 12 lots, capped at 8 per batch
        ("511010", 500, 500, 100, 15200),    # already at target
        ("512170", 100, 1000, 100, 3380),    # gap 9 lots
    ]
    with transaction(conn):
        conn.execute("INSERT INTO account (id, cash_cents) VALUES (1, ?)", (12_000_000,))
        for order, (code, held, target, lot, price) in enumerate(stocks):
            conn.execute(
                "INSERT INTO stocks (code, held, target, lot_size, price_cents, sort_order)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (code, held, target, lot, price, order),
            )
        conn.execute(
            "INSERT INTO ledger (kind, cash_delta_cents, cash_after_cents, note, created_at)"
            " VALUES ('SETUP', ?, ?, ?, ?)",
            (12_000_000, 12_000_000, "内置样例初始化", now_iso()),
        )
    return True


def replace_all(conn, cash_cents, stocks):
    """Wipe the book and install a fresh configuration (setup/reset)."""
    with transaction(conn):
        conn.execute("DELETE FROM issued_lists")
        conn.execute("DELETE FROM trials")
        conn.execute("DELETE FROM orders")
        conn.execute("DELETE FROM stocks")
        conn.execute("DELETE FROM ledger")
        conn.execute("DELETE FROM account")
        conn.execute("INSERT INTO account (id, cash_cents) VALUES (1, ?)", (cash_cents,))
        for order, spec in enumerate(stocks):
            conn.execute(
                "INSERT INTO stocks (code, held, target, lot_size, price_cents, sort_order)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (spec["code"], spec["held"], spec["target"], spec["lot_size"],
                 spec["price_cents"], order),
            )
        conn.execute(
            "INSERT INTO ledger (kind, cash_delta_cents, cash_after_cents, note, created_at)"
            " VALUES ('SETUP', ?, ?, ?, ?)",
            (cash_cents, cash_cents, "新建演练账本", now_iso()),
        )


def reset_demo(conn):
    with transaction(conn):
        conn.execute("DELETE FROM issued_lists")
        conn.execute("DELETE FROM trials")
        conn.execute("DELETE FROM orders")
        conn.execute("DELETE FROM stocks")
        conn.execute("DELETE FROM ledger")
        conn.execute("DELETE FROM account")
    seed_demo(conn)


def load_stocks(conn):
    rows = conn.execute(
        "SELECT code, held, target, lot_size, price_cents FROM stocks ORDER BY sort_order"
    ).fetchall()
    return [dict(row) for row in rows]


def load_cash(conn):
    row = conn.execute("SELECT cash_cents FROM account WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("账户尚未初始化")
    return row["cash_cents"]


def active_orders(conn, code=None):
    if code is None:
        rows = conn.execute(
            "SELECT * FROM orders WHERE status = 'ACTIVE' ORDER BY id"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM orders WHERE status = 'ACTIVE' AND code = ? ORDER BY id",
            (code,),
        ).fetchall()
    return [dict(row) for row in rows]


def locked_cents(conn):
    row = conn.execute(
        "SELECT COALESCE(SUM(lots_remaining * lot_size * price_cents), 0) AS locked"
        " FROM orders WHERE status = 'ACTIVE'"
    ).fetchone()
    return row["locked"]


def pending_shares(conn):
    rows = conn.execute(
        "SELECT code, SUM(lots_remaining * lot_size) AS shares FROM orders"
        " WHERE status = 'ACTIVE' GROUP BY code"
    ).fetchall()
    return {row["code"]: row["shares"] for row in rows}


def projected_holdings(conn):
    stocks = load_stocks(conn)
    pending = pending_shares(conn)
    return {s["code"]: s["held"] + pending.get(s["code"], 0) for s in stocks}


def snapshot_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def add_ledger(conn, kind, code, order_id, lots, cash_delta, lock_delta,
               cash_after, note=""):
    conn.execute(
        "INSERT INTO ledger (kind, code, order_id, lots, cash_delta_cents,"
        " lock_delta_cents, cash_after_cents, note, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (kind, code, order_id, lots, cash_delta, lock_delta, cash_after, note,
         now_iso()),
    )
