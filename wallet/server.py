"""JSON-over-HTTP front end.

Thin by design: routing, request parsing, and mapping errors to status codes.
No SQL and no balance arithmetic live here.

Every response is an envelope:
    {"success": true,  "data":  {...}}
    {"success": false, "error": {"code": "...", "message": "..."}}
"""

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from .errors import (
    DatabaseBusy,
    InvalidRequest,
    LengthRequired,
    MethodNotAllowed,
    PayloadTooLarge,
    RouteNotFound,
    UnsupportedMediaType,
    WalletError,
)
from .store import Wallet

log = logging.getLogger("wallet")

MAX_BODY_BYTES = 16 * 1024

# (method, path pattern, handler name, allowed body fields or None for no body)
ROUTES = [
    ("POST", ("accounts",), "create_account", None),
    ("GET", ("accounts", "{id}"), "get_account", None),
    ("POST", ("accounts", "{id}", "deposit"), "deposit", {"amount"}),
    ("POST", ("transfers",), "transfer", {"from", "to", "amount"}),
]


def match(pattern, segments):
    if len(pattern) != len(segments):
        return None
    params = []
    for want, got in zip(pattern, segments):
        if want == "{id}":
            params.append(got)
        elif want != got:
            return None
    return params


class WalletServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, wallet):
        super().__init__(address, Handler)
        self.wallet = wallet


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "wallet/2"

    # Unknown methods on known paths get a proper 405 rather than a 501.
    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    # ---- request handling ---------------------------------------------------

    def _handle(self, method):
        extra_headers = {}
        try:
            status, data = self._route(method)
            payload = {"success": True, "data": data}
        except WalletError as err:
            status, payload = err.status, {"success": False, "error": err.to_dict()}
            if isinstance(err, MethodNotAllowed):
                extra_headers["Allow"] = ", ".join(err.allowed)
            if isinstance(err, DatabaseBusy):
                extra_headers["Retry-After"] = "1"
            # The body may not have been read; don't reuse the connection.
            self.close_connection = True
        except Exception:
            log.exception("unhandled error on %s %s", method, self.path)
            status = 500
            payload = {"success": False, "error": {"code": "internal_error", "message": "internal error"}}
            self.close_connection = True
        self._send(status, payload, extra_headers)

    def _route(self, method):
        path = urlsplit(self.path).path
        segments = [unquote(s) for s in path.strip("/").split("/")] if path.strip("/") else []
        allowed = []
        for route_method, pattern, handler, fields in ROUTES:
            params = match(pattern, segments)
            if params is None:
                continue
            if route_method != method:
                allowed.append(route_method)
                continue
            body = self._read_body(fields)
            return getattr(self, "_" + handler)(*params, body=body)
        if allowed:
            raise MethodNotAllowed(f"{method} not allowed on {path}", allowed)
        raise RouteNotFound(f"no route for {path}")

    def _read_body(self, fields):
        """Parse and check the JSON body. `fields=None` means no body is expected."""
        if self.headers.get("Transfer-Encoding"):
            raise LengthRequired("chunked bodies are not supported; send Content-Length")
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except ValueError:
            raise InvalidRequest("invalid Content-Length") from None
        if length < 0:
            raise InvalidRequest("invalid Content-Length")

        if fields is None:
            if length:
                raise InvalidRequest("this endpoint takes no request body")
            return {}
        if raw_length is None:
            raise LengthRequired("Content-Length is required")
        if length > MAX_BODY_BYTES:
            raise PayloadTooLarge(f"request body must be at most {MAX_BODY_BYTES} bytes")
        media_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if media_type != "application/json":
            raise UnsupportedMediaType("Content-Type must be application/json")

        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError):
            raise InvalidRequest("request body must be valid UTF-8 JSON") from None
        if not isinstance(body, dict):
            raise InvalidRequest("request body must be a JSON object")
        missing = sorted(fields - body.keys())
        unknown = sorted(body.keys() - fields)
        if missing:
            raise InvalidRequest(f"missing field(s): {', '.join(missing)}")
        if unknown:
            raise InvalidRequest(f"unknown field(s): {', '.join(unknown)}")
        return body

    # ---- endpoints ----------------------------------------------------------

    @property
    def wallet(self):
        return self.server.wallet

    @property
    def idempotency_key(self):
        return self.headers.get("Idempotency-Key")

    def _create_account(self, body):
        return 201, self.wallet.create_account()

    def _get_account(self, account_id, body):
        return 200, self.wallet.get_account(account_id)

    def _deposit(self, account_id, body):
        return 200, self.wallet.deposit(account_id, body["amount"], idempotency_key=self.idempotency_key)

    def _transfer(self, body):
        return 200, self.wallet.transfer(
            body["from"], body["to"], body["amount"], idempotency_key=self.idempotency_key
        )

    # ---- output -------------------------------------------------------------

    def _send(self, status, payload, extra_headers):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in extra_headers.items():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        log.info("%s - %s", self.address_string(), fmt % args)


def _reject_constant(name):
    raise ValueError(f"{name} is not valid JSON")


def make_server(db_path="wallet.db", host="127.0.0.1", port=8000):
    return WalletServer((host, port), Wallet(db_path))


def serve(db_path="wallet.db", host="127.0.0.1", port=8000):
    server = make_server(db_path, host, port)
    log.warning("wallet listening on http://%s:%s (db: %s)", host, server.server_port, db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
