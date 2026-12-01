"""Minimal JSON-over-HTTP front end for the wallet.

POST /accounts                      -> 201 {"id", "balance"}
GET  /accounts/{id}                 -> 200 {"id", "balance"}
POST /accounts/{id}/deposit         {"amount"}             -> 200 {"id", "balance"}
POST /transfers                     {"from", "to", "amount"} -> 200 transfer
Deposit and transfer accept an optional `Idempotency-Key` header.
"""

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .store import BadRequest, NotFound, Wallet, WalletError

ACCOUNT = re.compile(r"^/accounts/([^/]+)$")
DEPOSIT = re.compile(r"^/accounts/([^/]+)/deposit$")


def make_handler(wallet):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self._dispatch(self._get)

        def do_POST(self):
            self._dispatch(self._post)

        def _get(self):
            m = ACCOUNT.match(self.path)
            if m:
                return 200, wallet.balance(m.group(1))
            raise NotFound("no such route")

        def _post(self):
            body = self._body()
            key = self.headers.get("Idempotency-Key")
            if self.path == "/accounts":
                return 201, wallet.create_account()
            m = DEPOSIT.match(self.path)
            if m:
                return 200, wallet.deposit(m.group(1), body.get("amount"), idempotency_key=key)
            if self.path == "/transfers":
                return 200, wallet.transfer(
                    body.get("from"), body.get("to"), body.get("amount"), idempotency_key=key
                )
            raise NotFound("no such route")

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                data = json.loads(self.rfile.read(length))
            except json.JSONDecodeError:
                raise BadRequest("body must be valid JSON")
            if not isinstance(data, dict):
                raise BadRequest("body must be a JSON object")
            return data

        def _dispatch(self, fn):
            try:
                status, payload = fn()
            except WalletError as err:
                status, payload = err.status, err.to_dict()
            except Exception:  # never leak a stack trace to the client
                status, payload = 500, {"error": "internal", "message": "internal error"}
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass

    return Handler


def make_server(db_path="wallet.db", host="127.0.0.1", port=8000):
    return ThreadingHTTPServer((host, port), make_handler(Wallet(db_path)))


def serve(db_path="wallet.db", host="127.0.0.1", port=8000):
    server = make_server(db_path, host, port)
    print(f"wallet listening on http://{host}:{server.server_port} (db: {db_path})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
