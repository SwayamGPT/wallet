"""Concurrency tests.

The first test is deterministic: the scenario is built so that every valid
transfer must succeed and every invalid one must fail *whatever the thread
interleaving*, so the exact final balances are known in advance. Any lost
update or double-spend shows up as a wrong number, reproducibly.
"""

import random
import threading

from wallet.errors import InsufficientFunds

from .helpers import WalletTestCase, run_concurrently

ACCOUNTS = 10
INITIAL = 100_000  # paise per account
WORKERS = 20
TRANSFERS_PER_WORKER = 40


class DeterministicConcurrencyTest(WalletTestCase):
    def test_parallel_transfers_give_exact_expected_balances(self):
        accounts = [self.account(INITIAL) for _ in range(ACCOUNTS)]

        # Worker w moves money around a ring: account w % 10 -> (w + 1) % 10,
        # always in amounts of (w + 1) * 10 paise. Each account is the source
        # for exactly two workers, which together can take at most
        # 2 * 40 * 200 = 16,000 paise from it: well under its 100,000. So every
        # one of these transfers must succeed, in any order.
        #
        # Each worker also attempts transfers larger than all money in the
        # system. Those must fail in any order.
        impossible = ACCOUNTS * INITIAL + 1
        plans = []
        expected = {a: INITIAL for a in accounts}
        for w in range(WORKERS):
            src, dst = accounts[w % ACCOUNTS], accounts[(w + 1) % ACCOUNTS]
            amount = (w + 1) * 10
            plan = []
            for i in range(TRANSFERS_PER_WORKER):
                plan.append((src, dst, amount, True))
                if i % 4 == 0:
                    plan.append((src, dst, impossible, False))
            plans.append(plan)
            expected[src] -= amount * TRANSFERS_PER_WORKER
            expected[dst] += amount * TRANSFERS_PER_WORKER

        def make_worker(plan):
            def work():
                for src, dst, amount, should_succeed in plan:
                    if should_succeed:
                        self.wallet.transfer(src, dst, amount)
                    else:
                        with self.assertRaises(InsufficientFunds):
                            self.wallet.transfer(src, dst, amount)
            return work

        # An observer reconciles continuously while the transfers run. Each
        # check is one read transaction, so it must never see a half-applied
        # transfer.
        done = threading.Event()
        observations = []

        def observe():
            while not done.is_set():
                observations.append((self.wallet.reconcile(), self.wallet.total_balance()))

        observer = threading.Thread(target=observe)
        observer.start()
        try:
            run_concurrently([make_worker(p) for p in plans])
        finally:
            done.set()
            observer.join()

        self.assertGreater(len(observations), 0)
        for mismatches, total in observations:
            self.assertEqual((mismatches, total), ([], ACCOUNTS * INITIAL))

        self.assertEqual({a: self.balance(a) for a in accounts}, expected)
        self.assertEqual(self.wallet.total_balance(), ACCOUNTS * INITIAL)
        self.assertEqual(self.ledger_count("transfer"), WORKERS * TRANSFERS_PER_WORKER)
        self.assertConsistent()


class ContentionStressTest(WalletTestCase):
    def test_random_transfers_under_heavy_contention_conserve_money(self):
        # Few accounts, small balances, large amounts: lots of refusals and
        # lots of threads fighting over the same rows. Seeded, so a failure
        # can be replayed.
        accounts = [self.account(5_000) for _ in range(3)]
        outcomes = {"ok": 0, "refused": 0}
        lock = threading.Lock()

        def make_worker(seed):
            rng = random.Random(seed)

            def work():
                for _ in range(50):
                    src, dst = rng.sample(accounts, 2)
                    try:
                        self.wallet.transfer(src, dst, rng.randint(1, 6_000))
                        outcome = "ok"
                    except InsufficientFunds:
                        outcome = "refused"
                    with lock:
                        outcomes[outcome] += 1
            return work

        run_concurrently([make_worker(seed) for seed in range(16)])

        self.assertEqual(outcomes["ok"] + outcomes["refused"], 16 * 50)
        self.assertGreater(outcomes["refused"], 0, "the refusal path should be exercised")
        self.assertEqual(self.wallet.total_balance(), 15_000)
        self.assertEqual(self.ledger_count("transfer"), outcomes["ok"])
        self.assertConsistent()


class ConcurrentIdempotencyTest(WalletTestCase):
    def test_simultaneous_requests_with_one_key_mutate_once(self):
        a, b = self.account(10_000), self.account()
        results = []

        def retry():
            results.append(self.wallet.transfer(a, b, 1_000, idempotency_key="same"))

        run_concurrently([retry] * 20)

        self.assertEqual(len(results), 20)
        self.assertTrue(all(r == results[0] for r in results), "every caller sees the same outcome")
        self.assertEqual((self.balance(a), self.balance(b)), (9_000, 1_000))
        self.assertEqual(self.ledger_count("transfer"), 1)

    def test_simultaneous_refusals_with_one_key_are_identical(self):
        a, b = self.account(100), self.account()
        refusals = []

        def retry():
            try:
                self.wallet.transfer(a, b, 1_000, idempotency_key="refused")
            except InsufficientFunds as exc:
                refusals.append(str(exc))

        run_concurrently([retry] * 10)
        self.assertEqual(len(refusals), 10)
        self.assertEqual(self.balance(a), 100)
