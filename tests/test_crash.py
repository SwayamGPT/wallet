"""Real process crashes, not simulated exceptions.

A child process runs a transfer and is killed with os._exit() (no cleanup, no
rollback, no finally blocks: as abrupt as kill -9) at one of two points:

- before commit: the debit, credit and ledger row have been written inside
  the open transaction. SQLite must discard all of it.
- after commit, before the response: the client never hears back. The
  operation must stay committed, and a retry with the same key must return
  the stored response without moving money again.
"""

import os
import subprocess
import sys

from wallet import Wallet

from .helpers import WalletTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHILD = """
import os, sys
from wallet import store

db, sender, recipient, crash_point = sys.argv[1:]

if crash_point == "before_commit":
    # _balance runs inside the transaction, after all writes, before COMMIT.
    store.Wallet._balance = staticmethod(lambda conn, account_id: os._exit(42))
else:
    # _unwrap runs after COMMIT, just before the result would be returned.
    store._unwrap = lambda status, body: os._exit(43)

store.Wallet(db).transfer(sender, recipient, 1_000, idempotency_key="crash-key")
sys.exit(0)  # not reached
"""


class CrashRecoveryTests(WalletTestCase):
    def crash_child(self, sender, recipient, crash_point):
        return subprocess.run(
            [sys.executable, "-c", CHILD, self.db_path, sender, recipient, crash_point],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )

    def test_crash_before_commit_leaves_no_trace(self):
        a, b = self.account(5_000), self.account()
        result = self.crash_child(a, b, "before_commit")
        self.assertEqual(result.returncode, 42, result.stderr)

        recovered = Wallet(self.db_path)  # as after a restart
        self.assertEqual(recovered.get_account(a)["balance"], 5_000)
        self.assertEqual(recovered.get_account(b)["balance"], 0)
        self.assertEqual(self.ledger_count("transfer"), 0)
        self.assertEqual(recovered.reconcile(), [])
        # The key was never recorded: the retry really executes.
        recovered.transfer(a, b, 1_000, idempotency_key="crash-key")
        self.assertEqual(recovered.get_account(b)["balance"], 1_000)

    def test_crash_after_commit_is_recovered_by_idempotent_retry(self):
        a, b = self.account(5_000), self.account()
        result = self.crash_child(a, b, "after_commit")
        self.assertEqual(result.returncode, 43, result.stderr)

        recovered = Wallet(self.db_path)
        self.assertEqual(recovered.get_account(b)["balance"], 1_000)  # committed
        replay = recovered.transfer(a, b, 1_000, idempotency_key="crash-key")
        self.assertEqual((replay["sender_balance"], replay["recipient_balance"]), (4_000, 1_000))
        self.assertEqual(recovered.get_account(b)["balance"], 1_000)  # not applied twice
        self.assertEqual(self.ledger_count("transfer"), 1)
        self.assertEqual(recovered.reconcile(), [])
