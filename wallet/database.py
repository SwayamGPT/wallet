"""SQLite persistence: connections, schema, and transaction boundaries.

This is the only module that knows how connections are configured and how
transactions begin and end. Business code asks for `transaction()` (a
serialised write) or `snapshot()` (a consistent read) and does its work inside.
"""

import re
import sqlite3
from contextlib import closing, contextmanager

from .errors import DatabaseBusy

SCHEMA_VERSION = 3

# Monetary limits, in paise. Both are enforced by the schema as well as by
# the business layer, and both keep every sum far below SQLite's 2^63 - 1.
MAX_AMOUNT = 10**12   # per deposit or transfer: ₹1,000 crore
MAX_BALANCE = 10**15  # per account: ₹10 lakh crore

SCHEMA = f"""
CREATE TABLE accounts (
    id         TEXT    PRIMARY KEY,
    -- typeof() guard: SQLite silently turns integer overflow into REAL.
    balance    INTEGER NOT NULL DEFAULT 0
               CHECK (typeof(balance) = 'integer' AND balance BETWEEN 0 AND {MAX_BALANCE}),
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
-- Accounts are permanent: the ledger refers to them forever.
CREATE TRIGGER accounts_no_delete BEFORE DELETE ON accounts
BEGIN SELECT RAISE(ABORT, 'accounts cannot be deleted'); END;
CREATE TRIGGER accounts_immutable_identity BEFORE UPDATE OF id, created_at ON accounts
BEGIN SELECT RAISE(ABORT, 'account identity is immutable'); END;

-- Append-only audit trail. Account balances are the current state; the
-- ledger holds enough to rebuild them: balance = credits - debits.
CREATE TABLE ledger (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL CHECK (kind IN ('deposit', 'transfer')),
    from_id    TEXT    REFERENCES accounts(id),
    to_id      TEXT    NOT NULL REFERENCES accounts(id),
    amount     INTEGER NOT NULL
               CHECK (typeof(amount) = 'integer' AND amount BETWEEN 1 AND {MAX_AMOUNT}),
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (
        (kind = 'deposit'  AND from_id IS NULL) OR
        (kind = 'transfer' AND from_id IS NOT NULL AND from_id <> to_id)
    )
);
CREATE INDEX ledger_from_id ON ledger (from_id);
CREATE INDEX ledger_to_id   ON ledger (to_id);
CREATE TRIGGER ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;

CREATE TABLE idempotency (
    key             TEXT    PRIMARY KEY,
    request_hash    TEXT    NOT NULL,
    response_status INTEGER NOT NULL,
    response_body   TEXT    NOT NULL,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TRIGGER idempotency_no_update BEFORE UPDATE ON idempotency
BEGIN SELECT RAISE(ABORT, 'idempotency records are immutable'); END;
"""

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _statements(script):
    """Split a script into statements (trigger bodies contain semicolons)."""
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer.strip()
            buffer = ""
    if buffer.strip():
        raise ValueError(f"incomplete SQL statement: {buffer!r}")


def _is_busy(exc):
    return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY or "locked" in str(exc)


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
        """The only place connections are made, so every one is configured alike."""
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=self.busy_timeout)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")  # fsync on every commit
        return conn

    def _initialize(self):
        with closing(self.connect()) as conn:
            # Persistent per file; must be set outside a transaction.
            conn.execute("PRAGMA journal_mode = WAL")
        # Check the version and create the schema under one write lock, so two
        # processes starting at once can't both decide to create it, and a
        # failure part-way leaves no half-made schema behind.
        with self.transaction() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            has_tables = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone()
            if has_tables:
                raise RuntimeError(
                    f"{self.path} has schema version {version}, expected {SCHEMA_VERSION}; "
                    "move it aside to start fresh"
                )
            for statement in _statements(SCHEMA):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def transaction(self):
        """A serialised write transaction.

        `BEGIN IMMEDIATE` takes SQLite's write lock before any statement runs,
        so concurrent writers queue instead of interleaving. Commits if the
        block finishes, rolls back on any exception. If the lock can't be had
        within the busy timeout, raises DatabaseBusy before anything happens.
        """
        with closing(self.connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if _is_busy(exc):
                    raise DatabaseBusy("the database is busy; retry shortly") from None
                raise
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    @contextmanager
    def snapshot(self):
        """A read transaction: every statement inside sees the same committed state."""
        with closing(self.connect()) as conn:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                conn.execute("ROLLBACK")


@contextmanager
def savepoint(conn, name):
    """Nested scope inside a transaction: undone on exception, kept otherwise.

    Released on both paths, so it never outlives the block.
    """
    if not _IDENTIFIER.match(name):  # names are interpolated into SQL
        raise ValueError(f"invalid savepoint name: {name!r}")
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        conn.execute(f"ROLLBACK TO {name}")
        conn.execute(f"RELEASE {name}")
        raise
    conn.execute(f"RELEASE {name}")
