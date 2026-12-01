import json
import os
import random
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from wallet import IdempotencyConflict, InsufficientFunds, Wallet
from wallet.server import make_server


class WalletTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "wallet.db")
        self.wallet = Wallet(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def funded(self, amount):
        acc = self.wallet.create_account()["id"]
        if amount:
            self.wallet.deposit(acc, amount)
        return acc


class CoreTests(WalletTestCase):
    def test_transfer_succeeds(self):
        a, b = self.funded(10_000), self.funded(0)
        result = self.wallet.transfer(a, b, 2_500)
        self.assertEqual(result["from"]["balance"], 7_500)
        self.assertEqual(result["to"]["balance"], 2_500)
        self.assertEqual(self.wallet.balance(a)["balance"], 7_500)
        self.assertEqual(self.wallet.balance(b)["balance"], 2_500)

    def test_transfer_refused_when_it_would_go_below_zero(self):
        a, b = self.funded(1_000), self.funded(0)
        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(a, b, 1_001)
        self.assertEqual(self.wallet.balance(a)["balance"], 1_000)
        self.assertEqual(self.wallet.balance(b)["balance"], 0)

    def test_transfer_of_exact_balance_is_allowed(self):
        a, b = self.funded(1_000), self.funded(0)
        self.wallet.transfer(a, b, 1_000)
        self.assertEqual(self.wallet.balance(a)["balance"], 0)


class IdempotencyTests(WalletTestCase):
    def test_same_key_twice_moves_money_once(self):
        a, b = self.funded(10_000), self.funded(0)
        first = self.wallet.transfer(a, b, 3_000, idempotency_key="k1")
        second = self.wallet.transfer(a, b, 3_000, idempotency_key="k1")
        self.assertEqual(first, second)
        self.assertEqual(self.wallet.balance(a)["balance"], 7_000)
        self.assertEqual(self.wallet.balance(b)["balance"], 3_000)

    def test_deposit_with_same_key_applies_once(self):
        a = self.funded(0)
        self.wallet.deposit(a, 500, idempotency_key="d1")
        self.wallet.deposit(a, 500, idempotency_key="d1")
        self.assertEqual(self.wallet.balance(a)["balance"], 500)

    def test_refusal_is_replayed_even_after_funds_arrive(self):
        a, b = self.funded(100), self.funded(0)
        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(a, b, 500, idempotency_key="k2")
        self.wallet.deposit(a, 1_000)
        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(a, b, 500, idempotency_key="k2")
        self.assertEqual(self.wallet.balance(b)["balance"], 0)

    def test_key_reused_for_different_request_is_rejected(self):
        a, b = self.funded(10_000), self.funded(0)
        self.wallet.transfer(a, b, 100, idempotency_key="k3")
        with self.assertRaises(IdempotencyConflict):
            self.wallet.transfer(a, b, 200, idempotency_key="k3")
        self.assertEqual(self.wallet.balance(b)["balance"], 100)


class ConcurrencyTests(WalletTestCase):
    def test_concurrent_transfers_conserve_money(self):
        accounts = [self.funded(10_000) for _ in range(5)]
        start_total = self.wallet.total()
        stats = {"ok": 0, "refused": 0}
        lock = threading.Lock()
        barrier = threading.Barrier(16)

        def worker(seed):
            rng = random.Random(seed)
            barrier.wait()  # release all threads at once
            for _ in range(50):
                src, dst = rng.sample(accounts, 2)
                try:
                    self.wallet.transfer(src, dst, rng.randint(1, 8_000))
                    outcome = "ok"
                except InsufficientFunds:
                    outcome = "refused"
                with lock:
                    stats[outcome] += 1

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(stats["ok"] + stats["refused"], 16 * 50)
        self.assertGreater(stats["refused"], 0, "test should exercise the refusal path")
        self.assertEqual(self.wallet.total(), start_total)
        for acc in accounts:
            self.assertGreaterEqual(self.wallet.balance(acc)["balance"], 0)

    def test_concurrent_retries_with_same_key_apply_once(self):
        a, b = self.funded(10_000), self.funded(0)
        barrier = threading.Barrier(10)

        def retry():
            barrier.wait()
            self.wallet.transfer(a, b, 1_000, idempotency_key="same")

        threads = [threading.Thread(target=retry) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.wallet.balance(b)["balance"], 1_000)


class PersistenceTests(WalletTestCase):
    def test_data_survives_restart(self):
        a, b = self.funded(5_000), self.funded(0)
        self.wallet.transfer(a, b, 1_234, idempotency_key="p1")

        reopened = Wallet(self.db)  # fresh instance on the same file
        self.assertEqual(reopened.balance(a)["balance"], 3_766)
        self.assertEqual(reopened.balance(b)["balance"], 1_234)
        reopened.transfer(a, b, 1_234, idempotency_key="p1")  # key remembered too
        self.assertEqual(reopened.balance(b)["balance"], 1_234)


class HttpTests(WalletTestCase):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.db, port=0)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def call(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_end_to_end(self):
        status, a = self.call("POST", "/accounts")
        self.assertEqual(status, 201)
        _, b = self.call("POST", "/accounts")

        status, body = self.call("POST", f"/accounts/{a['id']}/deposit", {"amount": 10_000})
        self.assertEqual((status, body["balance"]), (200, 10_000))

        key = {"Idempotency-Key": "http-1"}
        transfer = {"from": a["id"], "to": b["id"], "amount": 4_000}
        self.assertEqual(self.call("POST", "/transfers", transfer, key)[0], 200)
        self.assertEqual(self.call("POST", "/transfers", transfer, key)[0], 200)

        status, body = self.call("POST", "/transfers", {"from": a["id"], "to": b["id"], "amount": 6_001})
        self.assertEqual((status, body["error"]), (409, "insufficient_funds"))

        self.assertEqual(self.call("GET", f"/accounts/{a['id']}")[1]["balance"], 6_000)
        self.assertEqual(self.call("GET", f"/accounts/{b['id']}")[1]["balance"], 4_000)

    def test_bad_input(self):
        _, a = self.call("POST", "/accounts")
        self.assertEqual(self.call("POST", f"/accounts/{a['id']}/deposit", {"amount": -5})[0], 400)
        self.assertEqual(self.call("POST", f"/accounts/{a['id']}/deposit", {"amount": 1.5})[0], 400)
        self.assertEqual(self.call("GET", "/accounts/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
