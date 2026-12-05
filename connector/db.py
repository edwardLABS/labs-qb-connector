"""Storage: connections, synced customers, requests, activity log.

Uses PostgreSQL when DATABASE_URL is set (hosted), otherwise a local SQLite file (desktop testing).
Queries are written once with ? placeholders and work on both.
"""
import json
import sqlite3
import threading
import time

from . import config

POSTGRES = bool(config.DATABASE_URL)

SCHEMA = """
CREATE TABLE IF NOT EXISTS connections (
    company TEXT PRIMARY KEY,
    realm_id TEXT NOT NULL,
    qb_company_name TEXT,
    access_token TEXT,
    access_expires_at BIGINT,
    refresh_token TEXT,
    refresh_expires_at BIGINT,
    connected_at BIGINT,
    last_sync_at BIGINT
);
CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    company TEXT NOT NULL,
    created_at BIGINT NOT NULL
);
-- One row per real-world customer, whichever QuickBooks file(s) it is in.
-- The job register stores customers.id.
CREATE TABLE IF NOT EXISTS customers (
    id {serial},
    name TEXT NOT NULL,
    name_key TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS customers_key ON customers(name_key);
-- One row per customer record in a QuickBooks file.
CREATE TABLE IF NOT EXISTS qb_customers (
    company TEXT NOT NULL,
    qb_id TEXT NOT NULL,
    customer_id BIGINT NOT NULL REFERENCES customers(id),
    display_name TEXT NOT NULL,
    full_name TEXT,
    company_name TEXT,
    email TEXT,
    phone TEXT,
    bill_addr TEXT,
    currency TEXT,
    parent_qb_id TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    sync_token TEXT,
    PRIMARY KEY (company, qb_id)
);
CREATE INDEX IF NOT EXISTS qb_customers_customer ON qb_customers(customer_id);
CREATE TABLE IF NOT EXISTS requests (
    id {serial},
    company TEXT NOT NULL,
    fields TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    requested_at BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    decided_by TEXT,
    decided_at BIGINT,
    decision_note TEXT,
    qb_id TEXT
);
CREATE TABLE IF NOT EXISTS user_prefs (
    user_name TEXT PRIMARY KEY,
    theme TEXT NOT NULL,
    updated_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id {serial},
    at BIGINT NOT NULL,
    actor TEXT,
    action TEXT NOT NULL,
    company TEXT,
    detail TEXT
)
"""

_lock = threading.RLock()      # desktop (SQLite): one shared connection, one statement at a time
_conn = None
_in_tx = threading.local()     # kept for symmetry with the other apps (the connector has no transactions)
POOL_SIZE = 4                  # hosted: up to this many statements run at once (several users no longer queue)
_idle = []                     # hosted: open connections not in use right now
_idle_lock = threading.Lock()
_slots = threading.BoundedSemaphore(POOL_SIZE)


def _connect():
    if POSTGRES:
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(config.DATABASE_URL, autocommit=True, row_factory=dict_row)
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _take():
    """A pooled connection (hosted). Waits while all POOL_SIZE connections are busy."""
    _slots.acquire()
    with _idle_lock:
        conn = _idle.pop() if _idle else None
    if conn is not None and not conn.closed:
        return conn
    try:
        return _connect()
    except BaseException:
        _slots.release()
        raise


def _give(conn, broken=False):
    """Put a connection back for the next statement, or close it if it dropped or was left mid-transaction."""
    try:
        if broken or conn.closed or conn.info.transaction_status.name != "IDLE":
            drop = [conn]
            if broken:   # the database restarted or the network dropped: the idle ones are likely dead too
                with _idle_lock:
                    drop += _idle[:]
                    _idle.clear()
            for c in drop:
                try:
                    c.close()
                except Exception:
                    pass
        else:
            with _idle_lock:
                _idle.append(conn)
    finally:
        _slots.release()


def _execute(conn, sql, args, want):
    cur = conn.execute(sql, args)
    if want == "all":
        return [dict(r) for r in cur.fetchall()]
    if want == "one":
        return dict(cur.fetchone())
    return None


def _fetch(sql, args=(), want="none"):
    """Run one statement, reconnecting once if the connection dropped.

    Hosted: on a pooled connection, so requests from several users run at the same time; inside
    transaction() on that transaction's own connection. Desktop: on one shared SQLite connection."""
    global _conn
    if not POSTGRES:
        with _lock:
            if _conn is None:
                _conn = _connect()
            return _execute(_conn, sql, args, want)
    sql = sql.replace("?", "%s")
    held = getattr(_in_tx, "conn", None)
    if held is not None:
        return _execute(held, sql, args, want)
    for attempt in (1, 2):
        conn = _take()
        try:
            result = _execute(conn, sql, args, want)
        except BaseException as err:
            dropped = conn.closed or type(err).__name__ in ("OperationalError", "InterfaceError")
            _give(conn, broken=dropped or not isinstance(err, Exception))
            if dropped and attempt == 1:
                continue
            raise
        _give(conn)
        return result


# Columns added after the first release, as (table, column, type). Added in place at startup.
ADDED_COLUMNS = [
    ("requests", "register_id", "BIGINT"),      # the customer the request ended up as
    ("requests", "merged", "INTEGER NOT NULL DEFAULT 0"),  # 1 = matched to an existing customer
    ("requests", "job_ref", "TEXT"),            # job number, when asked for from the job log
    ("requests", "requested_via", "TEXT"),      # e.g. "app:<id>" when another app sent it
]


def init():
    serial = "BIGSERIAL PRIMARY KEY" if POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
    for statement in SCHEMA.format(serial=serial).split(";"):
        _fetch(statement)
    for table, column, kind in ADDED_COLUMNS:
        if POSTGRES:
            _fetch(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {kind}")
        elif column not in {r["name"] for r in rows(f"PRAGMA table_info({table})")}:
            _fetch(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")


def rows(sql, args=()):
    return _fetch(sql, args, "all")


def row(sql, args=()):
    found = rows(sql, args)
    return found[0] if found else None


def run(sql, args=()):
    _fetch(sql, args)


def insert(sql, args=()):
    """Run an INSERT on a table with an id column and return the new id."""
    return _fetch(sql + " RETURNING id", args, "one")["id"]


def log(action, actor=None, company=None, detail=None):
    run(
        "INSERT INTO audit_log (at, actor, action, company, detail) VALUES (?,?,?,?,?)",
        (int(time.time()), actor, action, company, json.dumps(detail) if detail is not None else None),
    )
