import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing

from wallet import Wallet


class WalletTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "wallet.db")
        self.wallet = Wallet(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def account(self, balance=0):
        account_id = self.wallet.create_account()["id"]
        if balance:
            self.wallet.deposit(account_id, balance)
        return account_id

    def balance(self, account_id):
        return self.wallet.get_account(account_id)["balance"]

    def raw(self):
        """A bare connection for inspecting or tampering with the database."""
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON")
        return closing(conn)

    def ledger_count(self, kind=None):
        with self.raw() as conn:
            if kind is None:
                return conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM ledger WHERE kind = ?", (kind,)).fetchone()[0]

    def assertConsistent(self):
        """Ledger and balances agree, and nothing is negative."""
        self.assertEqual(self.wallet.reconcile(), [])
        with self.raw() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM accounts WHERE balance < 0").fetchone()[0], 0)


def run_concurrently(workers):
    """Start every callable at the same instant; re-raise the first failure.

    Exceptions in threads are otherwise silently swallowed, which would let a
    broken test pass.
    """
    barrier = threading.Barrier(len(workers))
    errors = []

    def wrap(fn):
        def run():
            barrier.wait()
            try:
                fn()
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
        return run

    threads = [threading.Thread(target=wrap(fn)) for fn in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
