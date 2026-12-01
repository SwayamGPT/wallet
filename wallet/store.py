"""Wallet business rules: accounts, deposits, transfers, idempotency.

All amounts are integers in paise. No floating point touches money anywhere.

Each deposit or transfer is one database transaction:

    validate input            (outside the transaction: bad input is not an operation)
    BEGIN IMMEDIATE           (serialises writers)
      idempotency lookup      -> replay the stored outcome if the key was seen
      SAVEPOINT
        checks + balance updates + ledger row
      on a business refusal: ROLLBACK TO SAVEPOINT (undoes any partial
        writes, e.g. a debit made before the credit was refused)
      record the outcome under the idempotency key
    COMMIT                    (outcome and its effects become durable together)
"""

import hashlib
import json
import uuid

from .database import MAX_AMOUNT, MAX_BALANCE, Database, savepoint
from .errors import (
    REPLAYABLE,
    AccountNotFound,
    BalanceLimitExceeded,
    IdempotencyConflict,
    InsufficientFunds,
    InvalidAccountId,
    InvalidAmount,
    InvalidIdempotencyKey,
    SameAccountTransfer,
)

MAX_IDEMPOTENCY_KEY_LENGTH = 255


# ---- input validation -------------------------------------------------------

def validate_amount(amount):
    # `type(...) is int` rather than isinstance: rejects bool (a subclass of
    # int) as well as floats, strings and None.
    if type(amount) is not int:
        raise InvalidAmount("amount must be an integer number of paise")
    if amount <= 0:
        raise InvalidAmount("amount must be positive")
    if amount > MAX_AMOUNT:
        raise InvalidAmount(f"amount must not exceed {MAX_AMOUNT} paise")
    return amount


def validate_account_id(account_id):
    """Returns the canonical (lowercase, hyphenated) form of a UUID."""
    if type(account_id) is not str:
        raise InvalidAccountId("account id must be a UUID string")
    try:
        return str(uuid.UUID(account_id))
    except ValueError:
        raise InvalidAccountId(f"invalid account id: {account_id!r}") from None


def validate_idempotency_key(key):
    if key is None:
        return None
    if (
        type(key) is not str
        or not 1 <= len(key) <= MAX_IDEMPOTENCY_KEY_LENGTH
        or not key.isascii()
        or not key.isprintable()
    ):
        raise InvalidIdempotencyKey(
            f"idempotency key must be 1-{MAX_IDEMPOTENCY_KEY_LENGTH} printable ASCII characters"
        )
    return key


def request_hash(request):
    """SHA-256 over a canonical JSON encoding of the validated request."""
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


# ---- the wallet -------------------------------------------------------------

class Wallet:
    def __init__(self, db_path="wallet.db", busy_timeout=30.0):
        self.db = Database(db_path, busy_timeout=busy_timeout)

    # reads

    def get_account(self, account_id):
        account_id = validate_account_id(account_id)
        with self.db.snapshot() as conn:
            row = conn.execute(
                "SELECT id, balance, created_at FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        if row is None:
            raise AccountNotFound(f"account {account_id} not found")
        return {"id": row[0], "balance": row[1], "created_at": row[2]}

    def total_balance(self):
        with self.db.snapshot() as conn:
            return conn.execute("SELECT COALESCE(SUM(balance), 0) FROM accounts").fetchone()[0]

    def reconcile(self):
        """Accounts whose stored balance disagrees with the ledger.

        For each account: balance = deposits + transfers in - transfers out.
        An empty list means the two representations agree.
        """
        with self.db.snapshot() as conn:
            rows = conn.execute(
                """
                SELECT a.id, a.balance,
                       COALESCE((SELECT SUM(amount) FROM ledger WHERE to_id = a.id), 0)
                     - COALESCE((SELECT SUM(amount) FROM ledger WHERE from_id = a.id), 0)
                FROM accounts a
                """
            ).fetchall()
        return [
            {"id": account_id, "balance": balance, "ledger_balance": derived}
            for account_id, balance, derived in rows
            if balance != derived
        ]

    # writes

    def create_account(self):
        account_id = str(uuid.uuid4())
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO accounts (id) VALUES (?)", (account_id,))
            created_at = conn.execute(
                "SELECT created_at FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()[0]
        return {"id": account_id, "balance": 0, "created_at": created_at}

    def deposit(self, account_id, amount, idempotency_key=None):
        account_id = validate_account_id(account_id)
        amount = validate_amount(amount)
        key = validate_idempotency_key(idempotency_key)
        request = {"operation": "deposit", "account_id": account_id, "amount": amount}

        def apply(conn):
            self._require_account(conn, account_id)
            self._credit(conn, account_id, amount)
            transaction_id = conn.execute(
                "INSERT INTO ledger (kind, to_id, amount) VALUES ('deposit', ?, ?)",
                (account_id, amount),
            ).lastrowid
            return {
                "transaction_id": transaction_id,
                "account_id": account_id,
                "amount": amount,
                "balance": self._balance(conn, account_id),
            }

        return self._execute(request, key, apply)

    def transfer(self, from_id, to_id, amount, idempotency_key=None):
        from_id = validate_account_id(from_id)
        to_id = validate_account_id(to_id)
        amount = validate_amount(amount)
        key = validate_idempotency_key(idempotency_key)
        if from_id == to_id:
            raise SameAccountTransfer("cannot transfer to the same account")
        request = {"operation": "transfer", "from": from_id, "to": to_id, "amount": amount}

        def apply(conn):
            self._require_account(conn, from_id)
            self._require_account(conn, to_id)
            # Check and debit in one statement: nothing can change the balance
            # between "is there enough?" and "take it".
            debited = conn.execute(
                "UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?",
                (amount, from_id, amount),
            ).rowcount
            if debited != 1:
                raise InsufficientFunds("insufficient balance for this transfer")
            # May refuse after the debit; the savepoint then undoes the debit.
            self._credit(conn, to_id, amount)
            transaction_id = conn.execute(
                "INSERT INTO ledger (kind, from_id, to_id, amount) VALUES ('transfer', ?, ?, ?)",
                (from_id, to_id, amount),
            ).lastrowid
            return {
                "transaction_id": transaction_id,
                "from": from_id,
                "to": to_id,
                "amount": amount,
                "sender_balance": self._balance(conn, from_id),
                "recipient_balance": self._balance(conn, to_id),
            }

        return self._execute(request, key, apply)

    # internals

    def _execute(self, request, key, apply):
        """Run `apply` in one transaction, with idempotency if a key is given.

        Business refusals (unknown account, insufficient funds) are normal
        outcomes: their savepoint is rolled back so no money moves, but the
        transaction still commits so the refusal is recorded under the key.
        Any other exception rolls back the whole transaction and records
        nothing, so the client can safely retry.
        """
        digest = request_hash(request)
        with self.db.transaction() as conn:
            if key is not None:
                stored = conn.execute(
                    "SELECT request_hash, response_status, response_body "
                    "FROM idempotency WHERE key = ?",
                    (key,),
                ).fetchone()
                if stored is not None:
                    if stored[0] != digest:
                        raise IdempotencyConflict(
                            "idempotency key was already used with a different request"
                        )
                    status, body = stored[1], json.loads(stored[2])
                    return _unwrap(status, body)

            try:
                with savepoint(conn, "operation"):
                    status, body = 200, apply(conn)
            except tuple(REPLAYABLE.values()) as refusal:
                status, body = refusal.status, refusal.to_dict()

            if key is not None:
                conn.execute(
                    "INSERT INTO idempotency (key, request_hash, response_status, response_body) "
                    "VALUES (?, ?, ?, ?)",
                    (key, digest, status, json.dumps(body)),
                )
        # Committed. Only now report the outcome.
        return _unwrap(status, body)

    @staticmethod
    def _credit(conn, account_id, amount):
        # Conditional, like the debit: refuse rather than exceed the limit.
        credited = conn.execute(
            "UPDATE accounts SET balance = balance + ? WHERE id = ? AND balance <= ?",
            (amount, account_id, MAX_BALANCE - amount),
        ).rowcount
        if credited != 1:
            raise BalanceLimitExceeded(f"account balance would exceed {MAX_BALANCE} paise")

    @staticmethod
    def _require_account(conn, account_id):
        if conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone() is None:
            raise AccountNotFound(f"account {account_id} not found")

    @staticmethod
    def _balance(conn, account_id):
        return conn.execute("SELECT balance FROM accounts WHERE id = ?", (account_id,)).fetchone()[0]


def _unwrap(status, body):
    if status >= 400:
        raise REPLAYABLE[body["code"]](body["message"])
    return body
