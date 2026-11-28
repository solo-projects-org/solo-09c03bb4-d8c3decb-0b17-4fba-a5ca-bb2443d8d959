"""SQLite connection and schema management.

The ledger is append-only: a posted batch stores only the per-store deltas it
introduced.  No table stores a per-batch copy of the whole ledger.  Cumulative
balances are derived with SQL/Python whenever they are needed.  The only
stored snapshot is the approved opening version (``openings`` /
``opening_balances``): one per handover, shared by all later audits.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    seq          INTEGER UNIQUE,           -- NULL while 补账中/失败, assigned at commit
    status       TEXT NOT NULL CHECK (status IN ('in_progress', 'posted', 'failed')),
    biz_date     TEXT,                     -- the day whose deltas this batch carries
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    committed_at TEXT,
    failed_at    TEXT
);

-- At most one supplementary batch may be open at a time.  This keeps the
-- "post the next consecutive batch" workflow unambiguous.
CREATE UNIQUE INDEX IF NOT EXISTS ux_batches_one_active
    ON batches(status) WHERE status = 'in_progress';

CREATE TABLE IF NOT EXISTS batch_deltas (
    batch_id    INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    store_code  TEXT NOT NULL,
    delta_cents INTEGER NOT NULL,
    PRIMARY KEY (batch_id, store_code)
);

CREATE INDEX IF NOT EXISTS ix_batch_deltas_store
    ON batch_deltas(store_code);

CREATE TABLE IF NOT EXISTS audit_runs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at           TEXT NOT NULL,
    watermark            INTEGER NOT NULL,
    opening_id           INTEGER REFERENCES openings(id),  -- NULL = 零期初（未采用交割表）
    source_filename      TEXT NOT NULL,
    page_count           INTEGER NOT NULL,
    row_count            INTEGER NOT NULL,
    full_export          INTEGER NOT NULL,
    earliest_break_page  INTEGER,
    earliest_break_reason TEXT,
    same_batch_possible  INTEGER NOT NULL,
    same_batch_intervals TEXT NOT NULL,
    pages_json           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_observations (
    run_id       INTEGER NOT NULL REFERENCES audit_runs(id) ON DELETE CASCADE,
    page_no      INTEGER NOT NULL,
    store_code   TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    PRIMARY KEY (run_id, page_no, store_code)
);

CREATE INDEX IF NOT EXISTS ix_audit_observations_run
    ON audit_observations(run_id, page_no);

-- 换账交割核准的期初版本。版本不可变；最新一条即当前启用版本，
-- 旧版本保留给历史核查按原记录查看。
CREATE TABLE IF NOT EXISTS openings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL,
    seq_a        INTEGER NOT NULL,     -- 先（较早）交割批号
    seq_b        INTEGER NOT NULL,     -- 后（较晚）交割批号
    store_count  INTEGER NOT NULL,     -- 非零期初门店数
    total_cents  INTEGER NOT NULL      -- 非零期初合计（展示用）
);

CREATE TABLE IF NOT EXISTS opening_balances (
    opening_id   INTEGER NOT NULL REFERENCES openings(id) ON DELETE CASCADE,
    store_code   TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,     -- 只存非零门店；未列的门店期初为零
    PRIMARY KEY (opening_id, store_code)
);
"""


def connect(path: str) -> sqlite3.Connection:
    """Open one SQLite connection with the settings this app relies on."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE_PATH"])
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db() -> None:
    conn = get_db()
    conn.executescript(SCHEMA)
    _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first release of the schema.

    Gunicorn workers each call ``init_db`` on boot, so another worker may win
    the ALTER race; a duplicate-column error is harmless in that case.
    """
    _add_column_if_missing(conn, "batches", "biz_date", "TEXT")
    _add_column_if_missing(conn, "audit_runs", "opening_id", "INTEGER")


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, ddl: str
) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column in columns:
        return
    try:  # pragma: no cover - only for databases created by older releases
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise
