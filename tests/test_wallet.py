import sqlite3
import threading
import uuid

from wallet import MAX_AMOUNT, MAX_BALANCE, Wallet
from wallet.database import savepoint
from wallet.errors import (
    AccountNotFound,
    BalanceLimitExceeded,
    DatabaseBusy,
    IdempotencyConflict,
    InsufficientFunds,
    InvalidAccountId,
    InvalidAmount,
    InvalidIdempotencyKey,
    SameAccountTransfer,
)

from .helpers import WalletTestCase, run_concurrently


class CoreTests(WalletTestCase):
    def test_new_account_starts_at_zero(self):
        account = self.wallet.create_account()
        self.assertEqual(account["balance"], 0)
        self.assertEqual(self.wallet.get_account(account["id"]), account)

    def test_deposit_increases_balance(self):
        a = self.account()
        result = self.wallet.deposit(a, 2_500)
        self.assertEqual(result["balance"], 2_500)
        self.wallet.deposit(a, 500)
        self.assertEqual(self.balance(a), 3_000)

    def test_transfer_succeeds(self):
        a, b = self.account(10_000), self.account()
        result = self.wallet.transfer(a, b, 2_500)
        self.assertEqual(
            {k: result[k] for k in ("from", "to", "amount", "sender_balance", "recipient_balance")},
            {"from": a, "to": b, "amount": 2_500, "sender_balance": 7_500, "recipient_balance": 2_500},
        )
        self.assertEqual((self.balance(a), self.balance(b)), (7_500, 2_500))
        self.assertConsistent()

    def test_transfer_refused_when_it_would_go_below_zero(self):
        a, b = self.account(1_000), self.account()
        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(a, b, 1_001)
        self.assertEqual((self.balance(a), self.balance(b)), (1_000, 0))
        self.assertEqual(self.ledger_count("transfer"), 0)

    def test_transfer_of_exact_balance_is_allowed(self):
        a, b = self.account(1_000), self.account()
        self.wallet.transfer(a, b, 1_000)
        self.assertEqual(self.balance(a), 0)

    def test_unknown_accounts_are_rejected(self):
        a = self.account(1_000)
        ghost = str(uuid.uuid4())
        with self.assertRaises(AccountNotFound):
            self.wallet.transfer(a, ghost, 100)
        with self.assertRaises(AccountNotFound):
            self.wallet.transfer(ghost, a, 100)
        with self.assertRaises(AccountNotFound):
            self.wallet.deposit(ghost, 100)
        with self.assertRaises(AccountNotFound):
            self.wallet.get_account(ghost)
        self.assertEqual(self.balance(a), 1_000)

    def test_self_transfer_is_rejected(self):
        a = self.account(1_000)
        with self.assertRaises(SameAccountTransfer):
            self.wallet.transfer(a, a, 100)
        # Same account written in a different (but equivalent) UUID form.
        with self.assertRaises(SameAccountTransfer):
            self.wallet.transfer(a, a.upper(), 100)


class ValidationTests(WalletTestCase):
    def test_amount_must_be_a_positive_integer(self):
        a, b = self.account(1_000), self.account()
        for bad in (True, False, 1.0, 10.5, "100", None, 0, -1, MAX_AMOUNT + 1, [100]):
            with self.subTest(amount=bad):
                with self.assertRaises(InvalidAmount):
                    self.wallet.deposit(a, bad)
                with self.assertRaises(InvalidAmount):
                    self.wallet.transfer(a, b, bad)
        self.assertEqual((self.balance(a), self.balance(b)), (1_000, 0))

    def test_max_amount_is_accepted(self):
        a = self.account()
        self.wallet.deposit(a, MAX_AMOUNT)
        self.assertEqual(self.balance(a), MAX_AMOUNT)

    def test_account_ids_must_be_uuids(self):
        for bad in ("nope", "", 123, None, "../accounts"):
            with self.subTest(account_id=bad):
                with self.assertRaises(InvalidAccountId):
                    self.wallet.get_account(bad)

    def test_idempotency_key_format(self):
        a = self.account()
        for bad in ("", "x" * 256, "tab\there", "ключ", 123):
            with self.subTest(key=bad):
                with self.assertRaises(InvalidIdempotencyKey):
                    self.wallet.deposit(a, 100, idempotency_key=bad)
        self.assertEqual(self.balance(a), 0)


class BalanceLimitTests(WalletTestCase):
    def near_limit(self, headroom):
        account_id = self.account()
        with self.raw() as conn:  # faster than 1,000 max-size deposits
            conn.execute("UPDATE accounts SET balance = ? WHERE id = ?", (MAX_BALANCE - headroom, account_id))
        return account_id

    def test_deposit_that_would_exceed_the_limit_is_refused(self):
        a = self.near_limit(100)
        self.wallet.deposit(a, 100)  # exactly at the limit is fine
        with self.assertRaises(BalanceLimitExceeded):
            self.wallet.deposit(a, 1, idempotency_key="lim")
        self.assertEqual(self.balance(a), MAX_BALANCE)
        with self.assertRaises(BalanceLimitExceeded):  # recorded, replayed
            self.wallet.deposit(a, 1, idempotency_key="lim")

    def test_refused_credit_undoes_the_debit(self):
        # The debit succeeds, then the credit is refused: the savepoint must
        # roll the debit back, or money would vanish.
        sender, recipient = self.account(5_000), self.near_limit(100)
        with self.assertRaises(BalanceLimitExceeded):
            self.wallet.transfer(sender, recipient, 101)
        self.assertEqual(self.balance(sender), 5_000)
        self.assertEqual(self.balance(recipient), MAX_BALANCE - 100)
        self.assertEqual(self.ledger_count("transfer"), 0)


class IdempotencyTests(WalletTestCase):
    def test_same_key_same_request_executes_once(self):
        a, b = self.account(10_000), self.account()
        first = self.wallet.transfer(a, b, 3_000, idempotency_key="k1")
        second = self.wallet.transfer(a, b, 3_000, idempotency_key="k1")
        self.assertEqual(first, second)  # same transaction_id too
        self.assertEqual((self.balance(a), self.balance(b)), (7_000, 3_000))
        self.assertEqual(self.ledger_count("transfer"), 1)

    def test_deposit_with_same_key_applies_once(self):
        a = self.account()
        self.wallet.deposit(a, 500, idempotency_key="d1")
        self.wallet.deposit(a, 500, idempotency_key="d1")
        self.assertEqual(self.balance(a), 500)

    def test_same_key_different_amount_is_a_conflict(self):
        a, b = self.account(10_000), self.account()
        self.wallet.transfer(a, b, 500, idempotency_key="k2")
        with self.assertRaises(IdempotencyConflict):
            self.wallet.transfer(a, b, 1_000, idempotency_key="k2")
        self.assertEqual(self.balance(b), 500)

    def test_same_key_different_operation_is_a_conflict(self):
        a, b = self.account(10_000), self.account()
        self.wallet.deposit(a, 500, idempotency_key="k3")
        with self.assertRaises(IdempotencyConflict):
            self.wallet.transfer(a, b, 500, idempotency_key="k3")

    def test_refusal_is_recorded_and_replayed(self):
        a, b = self.account(100), self.account()
        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(a, b, 500, idempotency_key="k4")
        self.wallet.deposit(a, 1_000)  # funds arrive afterwards
        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(a, b, 500, idempotency_key="k4")
        self.assertEqual(self.balance(b), 0)

    def test_invalid_input_is_not_recorded(self):
        a, b = self.account(1_000), self.account()
        with self.assertRaises(InvalidAmount):
            self.wallet.transfer(a, b, -5, idempotency_key="k5")
        # The key was never used, so a corrected request goes through.
        self.wallet.transfer(a, b, 5, idempotency_key="k5")
        self.assertEqual(self.balance(b), 5)

    def test_equivalent_account_id_forms_hash_the_same(self):
        a, b = self.account(1_000), self.account()
        self.wallet.transfer(a, b, 100, idempotency_key="k6")
        self.wallet.transfer(a.upper(), b.upper(), 100, idempotency_key="k6")
        self.assertEqual(self.balance(b), 100)


class LedgerTests(WalletTestCase):
    def test_every_successful_mutation_has_a_ledger_entry(self):
        a, b = self.account(), self.account()
        self.wallet.deposit(a, 5_000)
        self.wallet.transfer(a, b, 2_000)
        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(b, a, 9_999)
        self.assertEqual(self.ledger_count("deposit"), 1)
        self.assertEqual(self.ledger_count("transfer"), 1)
        self.assertConsistent()

    def test_reconcile_detects_drift(self):
        a = self.account(1_000)
        with self.raw() as conn:  # simulate a bug that skips the ledger
            conn.execute("UPDATE accounts SET balance = balance + 1 WHERE id = ?", (a,))
        self.assertEqual(self.wallet.reconcile(), [{"id": a, "balance": 1_001, "ledger_balance": 1_000}])

    def test_ledger_is_append_only(self):
        self.account(1_000)
        with self.raw() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE ledger SET amount = 1")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM ledger")

    def test_accounts_cannot_be_deleted_or_renamed(self):
        a = self.account()  # no ledger history, so foreign keys alone wouldn't stop a delete
        with self.raw() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM accounts WHERE id = ?", (a,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE accounts SET id = ? WHERE id = ?", (str(uuid.uuid4()), a))
        self.assertEqual(self.balance(a), 0)

    def test_integer_overflow_is_rejected_at_the_database_boundary(self):
        a = self.account(1)
        with self.raw() as conn:
            # 1 + (2^63 - 1) overflows; SQLite would store it as REAL.
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE accounts SET balance = balance + 9223372036854775807 WHERE id = ?", (a,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE accounts SET balance = ? WHERE id = ?", (MAX_BALANCE + 1, a))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO ledger (kind, to_id, amount) VALUES ('deposit', ?, ?)", (a, MAX_AMOUNT + 1))
        self.assertEqual(self.balance(a), 1)

    def test_schema_rejects_malformed_rows(self):
        a, b = self.account(), self.account()
        with self.raw() as conn:
            bad_rows = [
                ("UPDATE accounts SET balance = -1 WHERE id = ?", (a,)),
                ("UPDATE accounts SET balance = 1.5 WHERE id = ?", (a,)),
                ("INSERT INTO ledger (kind, from_id, to_id, amount) VALUES ('deposit', ?, ?, 1)", (a, b)),
                ("INSERT INTO ledger (kind, from_id, to_id, amount) VALUES ('transfer', NULL, ?, 1)", (a,)),
                ("INSERT INTO ledger (kind, from_id, to_id, amount) VALUES ('transfer', ?, ?, 1)", (a, a)),
                ("INSERT INTO ledger (kind, to_id, amount) VALUES ('deposit', ?, 0)", (a,)),
                ("INSERT INTO ledger (kind, to_id, amount) VALUES ('deposit', 'ghost', 1)", ()),
            ]
            for sql, params in bad_rows:
                with self.subTest(sql=sql):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(sql, params)


class TransactionBoundaryTests(WalletTestCase):
    def test_failure_after_writes_rolls_back_everything(self):
        a, b = self.account(5_000), self.account()
        with self.raw() as conn:  # fail on the ledger insert, i.e. after debit and credit
            conn.execute(
                "CREATE TRIGGER boom BEFORE INSERT ON ledger WHEN NEW.amount = 777 "
                "BEGIN SELECT RAISE(ABORT, 'boom'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.wallet.transfer(a, b, 777, idempotency_key="crash")
        self.assertEqual((self.balance(a), self.balance(b)), (5_000, 0))
        self.assertConsistent()

        # Nothing was recorded under the key, so the retry really executes.
        with self.raw() as conn:
            conn.execute("DROP TRIGGER boom")
        self.wallet.transfer(a, b, 777, idempotency_key="crash")
        self.assertEqual(self.balance(b), 777)

    def test_savepoint_undoes_only_its_own_writes(self):
        a = self.account()
        with self.wallet.db.transaction() as conn:
            conn.execute("UPDATE accounts SET balance = 10 WHERE id = ?", (a,))
            with self.assertRaises(ValueError):
                with savepoint(conn, "inner"):
                    conn.execute("UPDATE accounts SET balance = 99 WHERE id = ?", (a,))
                    raise ValueError
        self.assertEqual(self.balance(a), 10)

    def test_savepoint_names_are_validated(self):
        with self.wallet.db.transaction() as conn:
            with self.assertRaises(ValueError):
                with savepoint(conn, "x; DROP TABLE accounts"):
                    pass

    def test_busy_timeout_is_a_clean_retryable_error(self):
        impatient = Wallet(self.db_path, busy_timeout=0.1)
        a = self.account(1_000)
        with self.raw() as blocker:
            blocker.execute("BEGIN IMMEDIATE")  # hold the write lock
            with self.assertRaises(DatabaseBusy):
                impatient.deposit(a, 500, idempotency_key="busy")
            blocker.execute("ROLLBACK")
        self.assertEqual(self.balance(a), 1_000)
        # Nothing was recorded under the key, so the retry executes.
        impatient.deposit(a, 500, idempotency_key="busy")
        self.assertEqual(self.balance(a), 1_500)


class PersistenceTests(WalletTestCase):
    def test_data_survives_restart(self):
        a, b = self.account(5_000), self.account()
        self.wallet.transfer(a, b, 1_234, idempotency_key="p1")

        reopened = Wallet(self.db_path)  # a fresh instance on the same file
        self.assertEqual(reopened.get_account(a)["balance"], 3_766)
        self.assertEqual(reopened.get_account(b)["balance"], 1_234)
        reopened.transfer(a, b, 1_234, idempotency_key="p1")  # the key is remembered too
        self.assertEqual(reopened.get_account(b)["balance"], 1_234)
        self.assertEqual(reopened.reconcile(), [])

    def test_concurrent_first_start_initialises_once(self):
        fresh = self.db_path + ".fresh"
        run_concurrently([lambda: Wallet(fresh)] * 8)
        with sqlite3.connect(fresh) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_refuses_a_database_from_an_older_schema(self):
        with self.raw() as conn:
            conn.execute("PRAGMA user_version = 1")
        with self.assertRaises(RuntimeError):
            Wallet(self.db_path)
