"""Every error the service can return, each with a stable code and a status.

The store raises these and the HTTP layer turns them into responses. Neither
layer needs to know about the other's internals: the store never builds HTTP
responses, and the server never sees SQLite exceptions.
"""


class WalletError(Exception):
    status = 400
    code = "invalid_request"

    def to_dict(self):
        return {"code": self.code, "message": str(self)}


# ---- invalid input (400): never executed, never recorded for idempotency ----

class InvalidRequest(WalletError):
    pass


class InvalidAmount(WalletError):
    code = "invalid_amount"


class InvalidAccountId(WalletError):
    code = "invalid_account_id"


class SameAccountTransfer(WalletError):
    code = "same_account_transfer"


class InvalidIdempotencyKey(WalletError):
    code = "invalid_idempotency_key"


# ---- business outcomes: executed, refused, and recorded for idempotency ----

class AccountNotFound(WalletError):
    status = 404
    code = "account_not_found"


class InsufficientFunds(WalletError):
    status = 409
    code = "insufficient_funds"


class BalanceLimitExceeded(WalletError):
    status = 409
    code = "balance_limit_exceeded"


# ---- transient: nothing happened, nothing recorded, safe to retry ----

class DatabaseBusy(WalletError):
    status = 503
    code = "database_busy"


# ---- idempotency ----

class IdempotencyConflict(WalletError):
    status = 409
    code = "idempotency_conflict"


# ---- HTTP-level request errors (raised only by the server) ----

class RouteNotFound(WalletError):
    status = 404
    code = "not_found"


class MethodNotAllowed(WalletError):
    status = 405
    code = "method_not_allowed"

    def __init__(self, message, allowed):
        super().__init__(message)
        self.allowed = allowed


class LengthRequired(WalletError):
    status = 411
    code = "length_required"


class PayloadTooLarge(WalletError):
    status = 413
    code = "payload_too_large"


class UnsupportedMediaType(WalletError):
    status = 415
    code = "unsupported_media_type"


# Business outcomes that a stored idempotency record can replay.
REPLAYABLE = {cls.code: cls for cls in (AccountNotFound, InsufficientFunds, BalanceLimitExceeded)}
