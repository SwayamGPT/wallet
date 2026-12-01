"""Wallet storage and money rules, backed by SQLite.

All amounts are integers in paise. Every write runs inside `BEGIN IMMEDIATE`,
which takes SQLite's write lock at the start of the transaction, so concurrent
writers are serialised and a read-check-write can never interleave with another.
"""

import json
import sqlite3
import uuid
from contextlib import closing

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id      TEXT PRIMARY KEY,
    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0)
);
CREATE TABLE IF NOT EXISTS ledger (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL CHECK (kind IN ('deposit', 'transfer')),
    from_id    TEXT REFERENCES accounts(id),
    to_id      TEXT NOT NULL REFERENCES accounts(id),
    amount     INTEGER NOT NULL CHECK (amount > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS idempotency (
    key         TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    response    TEXT NOT NULL
);
"""


class WalletError(Exception):
    status = 400
    code = "bad_request"

    def to_dict(self):
        return {"error": self.code, "message": str(self)}


class BadRequest(WalletError):
    pass


class NotFound(WalletError):
    status = 404
    code = "not_found"


class InsufficientFunds(WalletError):
    status = 409
    code = "insufficient_funds"


class IdempotencyConflict(WalletError):
    status = 422
    code = "idempotency_key_reused"


ERRORS = {cls.code: cls for cls in (BadRequest, NotFound, InsufficientFunds, IdempotencyConflict)}


def _amount(value):
    # bool is a subclass of int; reject it explicitly.
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise BadRequest("amount must be a positive integer number of paise")
    return value


class Wallet:
    def __init__(self, db_path="wallet.db"):
        self.db_path = db_path
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    def _connect(self):
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    # ---- reads -------------------------------------------------------------

    def balance(self, account_id):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT balance FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise NotFound(f"account {account_id} not found")
        return {"id": account_id, "balance": row[0]}

    def total(self):
        """Sum of all balances. Used by tests to check money is conserved."""
        with closing(self._connect()) as conn:
            return conn.execute("SELECT COALESCE(SUM(balance), 0) FROM accounts").fetchone()[0]

    # ---- writes ------------------------------------------------------------

    def create_account(self):
        account_id = str(uuid.uuid4())
        with closing(self._connect()) as conn:
            conn.execute("INSERT INTO accounts (id, balance) VALUES (?, 0)", (account_id,))
        return {"id": account_id, "balance": 0}

    def deposit(self, account_id, amount, idempotency_key=None):
        request = {"op": "deposit", "account": account_id, "amount": amount}

        def work(conn):
            _amount(amount)
            cur = conn.execute(
                "UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, account_id)
            )
            if cur.rowcount == 0:
                raise NotFound(f"account {account_id} not found")
            conn.execute(
                "INSERT INTO ledger (kind, to_id, amount) VALUES ('deposit', ?, ?)",
                (account_id, amount),
            )
            (balance,) = conn.execute(
                "SELECT balance FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            return {"id": account_id, "balance": balance}

        return self._write(work, idempotency_key, request)

    def transfer(self, from_id, to_id, amount, idempotency_key=None):
        request = {"op": "transfer", "from": from_id, "to": to_id, "amount": amount}

        def work(conn):
            _amount(amount)
            if from_id == to_id:
                raise BadRequest("cannot transfer to the same account")
            for account_id in (from_id, to_id):
                if conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone() is None:
                    raise NotFound(f"account {account_id} not found")
            # The balance check and the debit are one statement, so there is
            # no window between "is there enough?" and "take it".
            cur = conn.execute(
                "UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?",
                (amount, from_id, amount),
            )
            if cur.rowcount == 0:
                raise InsufficientFunds(f"account {from_id} has insufficient funds")
            conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, to_id))
            cur = conn.execute(
                "INSERT INTO ledger (kind, from_id, to_id, amount) VALUES ('transfer', ?, ?, ?)",
                (from_id, to_id, amount),
            )
            balances = dict(
                conn.execute(
                    "SELECT id, balance FROM accounts WHERE id IN (?, ?)", (from_id, to_id)
                ).fetchall()
            )
            return {
                "transfer_id": cur.lastrowid,
                "from": {"id": from_id, "balance": balances[from_id]},
                "to": {"id": to_id, "balance": balances[to_id]},
                "amount": amount,
            }

        return self._write(work, idempotency_key, request)

    # ---- transaction + idempotency plumbing --------------------------------

    def _write(self, work, idempotency_key, request):
        """Run `work(conn)` in one write transaction.

        With an idempotency key, the first outcome (success *or* refusal) is
        stored in the same transaction as the money movement, and any later
        request with that key gets the stored outcome back without re-running.
        """
        fingerprint = json.dumps(request, sort_keys=True)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if idempotency_key is not None:
                    row = conn.execute(
                        "SELECT fingerprint, response FROM idempotency WHERE key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    if row is not None:
                        conn.execute("COMMIT")
                        if row[0] != fingerprint:
                            raise IdempotencyConflict(
                                "idempotency key was already used with a different request"
                            )
                        return _replay(json.loads(row[1]))

                try:
                    outcome = {"ok": work(conn)}
                except WalletError as err:
                    if idempotency_key is None:
                        raise
                    # Nothing was written by `work` before it raised (all checks
                    # precede the writes), so it is safe to commit the refusal.
                    outcome = {"err": err.to_dict()}

                if idempotency_key is not None:
                    conn.execute(
                        "INSERT INTO idempotency (key, fingerprint, response) VALUES (?, ?, ?)",
                        (idempotency_key, fingerprint, json.dumps(outcome)),
                    )
                conn.execute("COMMIT")
                return _replay(outcome)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


def _replay(outcome):
    if "err" in outcome:
        err = outcome["err"]
        raise ERRORS.get(err["error"], WalletError)(err["message"])
    return outcome["ok"]
