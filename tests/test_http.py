import http.client
import json
import threading
import uuid

from wallet.server import MAX_BODY_BYTES, make_server

from .helpers import WalletTestCase, run_concurrently


class HttpTestCase(WalletTestCase):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.db_path, port=0)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def request(self, method, path, body=None, headers=None, raw=None):
        """Returns (status, parsed envelope, response headers)."""
        headers = dict(headers or {})
        if raw is None and body is not None:
            raw = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read()), dict(resp.getheaders())
        finally:
            conn.close()

    def call(self, method, path, body=None, headers=None):
        status, envelope, _ = self.request(method, path, body, headers)
        return status, envelope

    def error_code(self, envelope):
        self.assertIs(envelope["success"], False)
        return envelope["error"]["code"]


class EndpointTests(HttpTestCase):
    def test_happy_path(self):
        status, created = self.call("POST", "/accounts")
        self.assertEqual(status, 201)
        self.assertIs(created["success"], True)
        a = created["data"]["id"]
        b = self.call("POST", "/accounts")[1]["data"]["id"]

        status, env = self.call("POST", f"/accounts/{a}/deposit", {"amount": 10_000})
        self.assertEqual((status, env["data"]["balance"]), (200, 10_000))

        status, env = self.call("POST", "/transfers", {"from": a, "to": b, "amount": 4_000})
        self.assertEqual(status, 200)
        self.assertEqual(env["data"]["sender_balance"], 6_000)
        self.assertEqual(env["data"]["recipient_balance"], 4_000)

        status, env = self.call("GET", f"/accounts/{a}")
        self.assertEqual((status, env["data"]["balance"]), (200, 6_000))

    def test_business_errors(self):
        a = self.account(1_000)
        b = self.account()
        status, env = self.call("POST", "/transfers", {"from": a, "to": b, "amount": 1_001})
        self.assertEqual((status, self.error_code(env)), (409, "insufficient_funds"))

        status, env = self.call("POST", "/transfers", {"from": a, "to": str(uuid.uuid4()), "amount": 1})
        self.assertEqual((status, self.error_code(env)), (404, "account_not_found"))

        status, env = self.call("POST", "/transfers", {"from": a, "to": a, "amount": 1})
        self.assertEqual((status, self.error_code(env)), (400, "same_account_transfer"))
        self.assertEqual(self.balance(a), 1_000)

    def test_balance_limit_and_busy(self):
        from wallet import MAX_BALANCE, Wallet
        a = self.account()
        with self.raw() as conn:
            conn.execute("UPDATE accounts SET balance = ? WHERE id = ?", (MAX_BALANCE, a))
        status, env = self.call("POST", f"/accounts/{a}/deposit", {"amount": 1})
        self.assertEqual((status, self.error_code(env)), (409, "balance_limit_exceeded"))

        self.server.wallet = Wallet(self.db_path, busy_timeout=0.1)
        with self.raw() as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            status, env, headers = self.request("POST", f"/accounts/{a}/deposit", {"amount": 1})
            blocker.execute("ROLLBACK")
        self.assertEqual((status, self.error_code(env), headers["Retry-After"]), (503, "database_busy", "1"))

    def test_idempotency_over_http(self):
        a, b = self.account(10_000), self.account()
        key = {"Idempotency-Key": "http-1"}
        transfer = {"from": a, "to": b, "amount": 4_000}
        first = self.call("POST", "/transfers", transfer, key)
        second = self.call("POST", "/transfers", transfer, key)
        self.assertEqual(first, second)
        self.assertEqual(self.balance(b), 4_000)

        status, env = self.call("POST", "/transfers", {**transfer, "amount": 1}, key)
        self.assertEqual((status, self.error_code(env)), (409, "idempotency_conflict"))

    def test_parallel_http_retries_with_one_key(self):
        a, b = self.account(10_000), self.account()
        responses = []

        def retry():
            responses.append(
                self.call("POST", "/transfers", {"from": a, "to": b, "amount": 700}, {"Idempotency-Key": "p"})
            )

        run_concurrently([retry] * 10)
        self.assertTrue(all(r == responses[0] for r in responses))
        self.assertEqual(responses[0][0], 200)
        self.assertEqual(self.balance(b), 700)
        self.assertEqual(self.ledger_count("transfer"), 1)


class ValidationTests(HttpTestCase):
    def setUp(self):
        super().setUp()
        self.a = self.account(1_000)
        self.b = self.account()

    def assertRejected(self, expected_status, expected_code, *args, **kwargs):
        status, env, _ = self.request(*args, **kwargs)
        self.assertEqual((status, self.error_code(env)), (expected_status, expected_code))

    def test_bad_amounts(self):
        for bad in (True, 1.5, 100.0, "100", 0, -1, None, 10**30):
            with self.subTest(amount=bad):
                self.assertRejected(400, "invalid_amount", "POST", f"/accounts/{self.a}/deposit", {"amount": bad})
        self.assertEqual(self.balance(self.a), 1_000)

    def test_malformed_bodies(self):
        url = f"/accounts/{self.a}/deposit"
        json_headers = {"Content-Type": "application/json"}
        for raw in (b"{", b"not json", b"[1, 2]", b'"str"', b'{"amount": NaN}', b"\xff\xfe"):
            with self.subTest(raw=raw):
                self.assertRejected(400, "invalid_request", "POST", url, headers=json_headers, raw=raw)
        self.assertRejected(400, "invalid_request", "POST", url, {})
        self.assertRejected(400, "invalid_request", "POST", url, {"amount": 1, "extra": 1})
        self.assertRejected(400, "invalid_request", "POST", "/transfers", {"from": self.a, "amount": 1})

    def test_content_type_must_be_json(self):
        self.assertRejected(
            415, "unsupported_media_type", "POST", f"/accounts/{self.a}/deposit",
            headers={"Content-Type": "text/plain"}, raw=b'{"amount": 1}',
        )
        # Parameters on the media type are fine.
        status, _, _ = self.request(
            "POST", f"/accounts/{self.a}/deposit",
            headers={"Content-Type": "application/json; charset=utf-8"}, raw=b'{"amount": 1}',
        )
        self.assertEqual(status, 200)

    def test_body_size_limit(self):
        raw = json.dumps({"amount": 1, "pad": "x" * MAX_BODY_BYTES}).encode()
        self.assertRejected(
            413, "payload_too_large", "POST", f"/accounts/{self.a}/deposit",
            headers={"Content-Type": "application/json"}, raw=raw,
        )

    def test_account_ids_and_routes(self):
        self.assertRejected(400, "invalid_account_id", "GET", "/accounts/not-a-uuid")
        self.assertRejected(404, "account_not_found", "GET", f"/accounts/{uuid.uuid4()}")
        self.assertRejected(404, "not_found", "GET", "/nope")
        self.assertRejected(404, "not_found", "GET", f"/accounts/{self.a}/deposit/extra")
        # Percent-encoded path segments are decoded before validation.
        status, env, _ = self.request("GET", "/accounts/" + self.a.replace("-", "%2D"))
        self.assertEqual((status, env["data"]["id"]), (200, self.a))

    def test_wrong_method(self):
        status, env, headers = self.request("DELETE", f"/accounts/{self.a}")
        self.assertEqual((status, self.error_code(env)), (405, "method_not_allowed"))
        self.assertEqual(headers["Allow"], "GET")
        self.assertRejected(405, "method_not_allowed", "GET", "/transfers")

    def test_bad_idempotency_key(self):
        self.assertRejected(
            400, "invalid_idempotency_key", "POST", f"/accounts/{self.a}/deposit",
            {"amount": 1}, headers={"Idempotency-Key": "x" * 300},
        )

    def test_create_account_takes_no_body(self):
        self.assertRejected(400, "invalid_request", "POST", "/accounts", {"balance": 1_000_000})
