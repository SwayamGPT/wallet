"""SQLite persistence: connections, schema, and transaction boundaries.

This is the only module that knows how connections are configured and how
transactions begin and end. Business code asks for `transaction()` (a
serialised write) or `snapshot()` (a consistent read) and does its work inside.
"""

import sqlite3
from contextlib import closing, contextmanager

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id         TEXT    PRIMARY KEY,
    -- typeof() guard: SQLite silently turns integer overflow into REAL.
    balance    INTEGER NOT NULL DEFAULT 0
               CHECK (typeof(balance) = 'integer' AND balance >= 0),
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- Append-only audit trail. Account balances are the current state; the
-- ledger holds enough to rebuild them: balance = credits - debits.
CREATE TABLE IF NOT EXISTS ledger (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL CHECK (kind IN ('deposit', 'transfer')),
    from_id    TEXT    REFERENCES accounts(id),
    to_id      TEXT    NOT NULL REFERENCES accounts(id),
    amount     INTEGER NOT NULL CHECK (typeof(amount) = 'integer' AND amount > 0),
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (
        (kind = 'deposit'  AND from_id IS NULL) OR
        (kind = 'transfer' AND from_id IS NOT NULL AND from_id <> to_id)
    )
);
CREATE INDEX IF NOT EXISTS ledger_from_id ON ledger (from_id);
CREATE INDEX IF NOT EXISTS ledger_to_id   ON ledger (to_id);

CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;

CREATE TABLE IF NOT EXISTS idempotency (
    key             TEXT    PRIMARY KEY,
    request_hash    TEXT    NOT NULL,
    response_status INTEGER NOT NULL,
    response_body   TEXT    NOT NULL,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TRIGGER IF NOT EXISTS idempotency_no_update BEFORE UPDATE ON idempotency
BEGIN SELECT RAISE(ABORT, 'idempotency records are immutable'); END;
"""


class Database:
    def __init__(self, path, busy_timeout=30.0):
        if path == ":memory:" or not path:
            # Each operation opens its own connection; an in-memory database
            # would be a different, empty database every time.
            raise ValueError("a file path is required")
        self.path = path
        self.busy_timeout = busy_timeout
        self._initialize()

    def connect(self):
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=self.busy_timeout)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")  # fsync on every commit
        return conn

    def _initialize(self):
        with closing(self.connect()) as conn:
            conn.execute("PRAGMA journal_mode = WAL")  # persistent, readers don't block the writer
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            has_tables = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'accounts'"
            ).fetchone()
            if has_tables and version != SCHEMA_VERSION:
                raise RuntimeError(
                    f"{self.path} has schema version {version}, expected {SCHEMA_VERSION}; "
                    "move it aside to start fresh"
                )
            # Schema and version stamp land together or not at all.
            conn.executescript(
                f"BEGIN IMMEDIATE; {SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;"
            )

    @contextmanager
    def transaction(self):
        """A serialised write transaction.

        `BEGIN IMMEDIATE` takes SQLite's write lock before any statement runs,
        so concurrent writers queue instead of interleaving. Commits if the
        block finishes, rolls back on any exception.
        """
        with closing(self.connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    @contextmanager
    def snapshot(self):
        """A read-only view that is consistent across several statements."""
        with closing(self.connect()) as conn:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                conn.execute("ROLLBACK")


@contextmanager
def savepoint(conn, name):
    """Nested scope inside a transaction: undone on exception, kept otherwise."""
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        conn.execute(f"ROLLBACK TO {name}")
        conn.execute(f"RELEASE {name}")
        raise
    conn.execute(f"RELEASE {name}")
