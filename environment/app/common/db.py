from __future__ import annotations

import contextlib
import pathlib
import sqlite3
import threading
from typing import Iterator


class VirtualClock:
    """Deterministic monotonic clock supporting millisecond timestamps and fractional-second rate limiting."""

    def __init__(self, initial_ms: int = 1_767_100_000_000) -> None:
        self._lock = threading.Lock()
        self._now_ms = int(initial_ms)

    def now_ms(self) -> int:
        with self._lock:
            return self._now_ms

    def tick_ms(self, step_ms: int = 1) -> int:
        with self._lock:
            self._now_ms += int(step_ms)
            return self._now_ms

    def now_sec(self) -> float:
        with self._lock:
            return self._now_ms / 1000.0

    def advance_ms(self, delta_ms: int) -> int:
        if delta_ms < 0:
            raise ValueError("delta_ms must be non-negative")
        with self._lock:
            self._now_ms += int(delta_ms)
            return self._now_ms


class GlobalSQLTracer:
    """Thread-safe SQL statement counter attachable via SQLite set_trace_callback."""

    def __init__(self) -> None:
        self._local = threading.local()

    @contextlib.contextmanager
    def capture(self) -> Iterator[list[str]]:
        buf: list[str] = []
        prev = getattr(self._local, "active_buf", None)
        self._local.active_buf = buf
        try:
            yield buf
        finally:
            self._local.active_buf = prev

    def on_sql(self, stmt: str) -> None:
        buf = getattr(self._local, "active_buf", None)
        if buf is not None:
            s = stmt.strip()
            if s and not s.upper().startswith("PRAGMA"):
                buf.append(s)


SQL_TRACER = GlobalSQLTracer()


def compute_fee_cents(gross_cents: int, fee_bps: int) -> int:
    if gross_cents <= 0:
        raise ValueError("gross_cents must be positive")
    if fee_bps < 0 or fee_bps > 5000:
        raise ValueError("fee_bps out of valid range 0..5000")
    return (int(gross_cents) * int(fee_bps) + 5000) // 10000


def connect_db(db_path: str | pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.set_trace_callback(SQL_TRACER.on_sql)
    return conn


@contextlib.contextmanager
def immediate_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def init_db(db_path: str | pathlib.Path) -> None:
    path = pathlib.Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    try:
        # Set WAL once at initialization
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS merchants (
                merchant_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                fee_bps INTEGER NOT NULL CHECK (fee_bps BETWEEN 0 AND 5000),
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS clearing_batches (
                batch_id TEXT PRIMARY KEY,
                cutoff_day TEXT NOT NULL,
                accepted_count INTEGER NOT NULL,
                duplicate_count INTEGER NOT NULL,
                gross_delta_cents INTEGER NOT NULL,
                fee_delta_cents INTEGER NOT NULL,
                net_delta_cents INTEGER NOT NULL,
                created_ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS clearing_entries (
                entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT NOT NULL UNIQUE,
                batch_id TEXT,
                merchant_id TEXT NOT NULL,
                channel TEXT NOT NULL,
                cutoff_day TEXT NOT NULL,
                entry_type TEXT NOT NULL CHECK (entry_type IN ('PAYMENT', 'REFUND')),
                gross_cents INTEGER NOT NULL,
                fee_cents INTEGER NOT NULL,
                net_cents INTEGER NOT NULL,
                created_ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ledger_postings (
                posting_id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL,
                account_code TEXT NOT NULL,
                direction TEXT NOT NULL CHECK (direction IN ('DEBIT', 'CREDIT')),
                amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
                cutoff_day TEXT NOT NULL,
                created_ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settlement_rollups (
                merchant_id TEXT NOT NULL,
                cutoff_day TEXT NOT NULL,
                channel TEXT NOT NULL,
                tx_count INTEGER NOT NULL DEFAULT 0,
                refund_count INTEGER NOT NULL DEFAULT 0,
                gross_cents INTEGER NOT NULL DEFAULT 0,
                fee_cents INTEGER NOT NULL DEFAULT 0,
                net_payable_cents INTEGER NOT NULL DEFAULT 0,
                updated_ts INTEGER NOT NULL,
                PRIMARY KEY (merchant_id, cutoff_day, channel)
            );

            CREATE TABLE IF NOT EXISTS capacity_telemetry (
                sample_id INTEGER PRIMARY KEY AUTOINCREMENT,
                tier TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                sql_count INTEGER NOT NULL,
                latency_us INTEGER NOT NULL,
                status_code INTEGER NOT NULL,
                recorded_ts INTEGER NOT NULL
            );
            """
        )
    finally:
        conn.close()
