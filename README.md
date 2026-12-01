# Wallet

A small wallet service. Accounts hold an integer balance in **paise**, and money moves between them over a JSON HTTP API. It uses only the Python 3.10+ standard library (`http.server`, `sqlite3`, `unittest`), with nothing to install.

```bash
python3 -m wallet        # serves http://127.0.0.1:8000, data in ./wallet.db
python3 -m unittest -v   # 52 tests, ~10 s
```

`PORT`, `HOST` and `WALLET_DB` override the defaults.

> This is a local engineering exercise, not a production financial service: there is no authentication, authorisation or deployment hardening.

## Features

- Create accounts, deposit, transfer, and read balances, all in integer paise.
- A transfer can never take a balance below zero, even under concurrent load.
- Each deposit or transfer is atomic: the balance changes and the ledger row commit together.
- `Idempotency-Key` support. Retries never double-apply, and a reused key with a changed request is rejected.
- An append-only ledger that can be reconciled against balances at any time.
- SQLite storage, fsynced on commit, so data survives a restart.

## Engineering guarantees

Each guarantee names what enforces it and the test that checks it. All of them assume SQLite's documented transaction behaviour on a local filesystem that honours `fsync`. Network filesystems, a disk that lies about flushing, or direct edits to the file bypass them.

| Guarantee | Enforced by | Verified by |
|---|---|---|
| **No negative balances** | conditional debit; `CHECK (balance BETWEEN 0 AND 10¹⁵)` | refused-transfer tests, deterministic and stress concurrency tests |
| **Atomic deposits and transfers.** Balances and the ledger row change together or not at all | one `BEGIN IMMEDIATE` transaction; savepoint undoes partial writes on refusal | failure-after-debit test, refused-credit test, crash-before-commit test |
| **No lost updates under concurrency** | writers serialised by `BEGIN IMMEDIATE` | exact per-account balances after 20 parallel workers |
| **No duplicate execution for a committed idempotency key** | key, request hash and outcome committed with the operation | replay, conflict, parallel same-key and crash-after-commit tests |
| **Committed transactions survive process restarts and crashes** | WAL with `synchronous = FULL` | restart test; child process killed with `os._exit` before and after commit |
| **Ledger entries are immutable** | triggers abort `UPDATE` and `DELETE` on `ledger` | append-only test |
| **Accounts are permanent** | triggers abort `DELETE` and any change of `id` or `created_at` | account-deletion test |
| **Money is always an integer** | `type(x) is int` validation; `typeof(...) = 'integer'` checks; limits far below 2⁶³ | validation tests, overflow-at-the-boundary test |
| **Balance/ledger drift is detectable** | `reconcile()`: balance = deposits + credits − debits, in one read transaction | drift test; an observer reconciling continuously *during* the concurrency test never sees a mismatch |

**Crash recovery, by when the crash happens:**

- **Before commit:** SQLite discards the open transaction. Money, ledger row and idempotency record all disappear, and a retry with the same key really executes.
- **After commit, before the HTTP response:** the operation stays committed. The client doesn't know that, so it retries with the same key and gets the stored response, and the money moves only once. This is the case idempotency keys exist for.
- **Lock not available within the busy timeout:** `503 database_busy` with `Retry-After: 1`. Nothing happened and nothing was recorded, so a retry is safe.

**Not guaranteed:** authentication or authorisation, multi-currency support, distributed transactions across services or databases, horizontal write scaling, or production-grade deployment security (TLS, rate limiting, audit access control).

## Architecture

```
wallet/server.py    HTTP: routing, body parsing and validation, status codes. No SQL, no arithmetic.
wallet/store.py     Business rules: Wallet, input validation, idempotency, balance changes.
wallet/database.py  Persistence: connections, schema, transaction() / snapshot() / savepoint().
wallet/errors.py    One exception per error, each with a stable code and a status.
```

The layers depend only downward. The server catches `WalletError` and renders `{code, message}` from it. The store raises domain errors and never builds HTTP responses. Only `database.py` knows how connections and transactions are set up.

## Database schema

```sql
accounts    (id TEXT PK, balance INTEGER CHECK (typeof(balance)='integer' AND balance BETWEEN 0 AND 10¹⁵),
             created_at)                       -- no DELETE, no change of id/created_at (triggers)
ledger      (id INTEGER PK, kind 'deposit'|'transfer', from_id → accounts, to_id → accounts,
             amount INTEGER CHECK (typeof(amount)='integer' AND amount BETWEEN 1 AND 10¹²), created_at,
             CHECK (deposit ⇒ from_id IS NULL; transfer ⇒ from_id IS NOT NULL AND from_id <> to_id))
idempotency (key TEXT PK, request_hash TEXT, response_status INTEGER, response_body TEXT, created_at)
```

- **Balances are the current state. The ledger is the audit trail.** Every successful deposit or transfer writes exactly one ledger row in the same transaction. That is enough to rebuild any balance: `deposits + transfers in − transfers out`. `Wallet.reconcile()` checks this, and the tests run it after every scenario.
- **The ledger is append-only.** Triggers abort any `UPDATE` or `DELETE`. Idempotency records can't be updated either.
- **No floats.** SQLite silently turns integer overflow into a `REAL`. The `typeof(...)='integer'` checks reject that. Amounts are capped at 10¹² paise per operation and balances at 10¹⁵ paise, far below 2⁶³. Both limits are enforced twice: as refusals in the code and as constraints in the schema.
- `ledger.from_id` and `ledger.to_id` are indexed, for foreign-key checks and reconciliation.
- `PRAGMA user_version` stamps the schema version. Checking the version, creating the schema and stamping the version all happen in one `BEGIN IMMEDIATE` transaction, so two processes starting at once can't race, and a failure leaves no half-made schema. A database file from an older schema is refused with a clear error.

## API

Every response is an envelope:

```json
{"success": true,  "data":  { ... }}
{"success": false, "error": {"code": "insufficient_funds", "message": "insufficient balance for this transfer"}}
```

| Method | Path | Body | Success |
|---|---|---|---|
| POST | `/accounts` | none | `201` `{id, balance: 0, created_at}` |
| GET | `/accounts/{id}` | none | `200` `{id, balance, created_at}` |
| POST | `/accounts/{id}/deposit` | `{"amount"}` | `200` `{transaction_id, account_id, amount, balance}` |
| POST | `/transfers` | `{"from", "to", "amount"}` | `200` `{transaction_id, from, to, amount, sender_balance, recipient_balance}` |

Deposits and transfers accept an optional `Idempotency-Key` header of 1–255 printable ASCII characters.

| Status | Codes |
|---|---|
| 400 | `invalid_request` (malformed JSON, not an object, missing or unknown fields), `invalid_amount`, `invalid_account_id`, `same_account_transfer`, `invalid_idempotency_key` |
| 404 | `account_not_found`, `not_found` (no such route) |
| 405 | `method_not_allowed` (with an `Allow` header) |
| 409 | `insufficient_funds`, `balance_limit_exceeded`, `idempotency_conflict` |
| 411 | `length_required` (no `Content-Length`, or a chunked body) |
| 413 | `payload_too_large` (body over 16 KiB) |
| 415 | `unsupported_media_type` (body without `application/json`) |
| 500 | `internal_error` (details are logged, never returned) |
| 503 | `database_busy` (write lock not available within the busy timeout; with `Retry-After`) |

An amount must be a JSON integer with `0 < amount ≤ 10¹²`. `true`, `1.0`, `"100"`, `NaN`, zero and negatives are all rejected. Account ids must be UUIDs and are normalised, so `ABC…` and `abc…` are the same account.

```bash
J='Content-Type: application/json'
A=$(curl -s -XPOST localhost:8000/accounts | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"]["id"])')
B=$(curl -s -XPOST localhost:8000/accounts | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"]["id"])')
curl -s -H "$J" localhost:8000/accounts/$A/deposit -d '{"amount": 10000}'
curl -s -H "$J" -H 'Idempotency-Key: t1' localhost:8000/transfers -d "{\"from\":\"$A\",\"to\":\"$B\",\"amount\":2500}"
curl -s localhost:8000/accounts/$B
```

## Concurrency guarantees

**Transfers are atomic.** The debit, the credit and the ledger entry happen inside one database transaction. If anything unexpected fails, the whole transaction is rolled back. SQLite's `BEGIN IMMEDIATE` serialises writers. Separately, the conditional balance update and the database constraints each prevent overdrafts on their own.

Three independent protections:

1. **`BEGIN IMMEDIATE`** takes the write lock before the first statement. Two transfers from an account holding ₹100 can't both read ₹100: the second waits (up to a 30 s busy timeout) until the first commits.
2. **A conditional debit:** `UPDATE accounts SET balance = balance - :amt WHERE id = :from AND balance >= :amt`. The check and the write are one statement. If `rowcount != 1`, the transfer is refused. Credits are conditional in the same way against the balance limit. If a credit is refused *after* the debit, the savepoint undoes the debit.
3. **`CHECK (balance >= 0)`** in the schema rejects a negative balance even if the code above were wrong.

All transaction boundaries live in `database.py`. `transaction()` commits when the block finishes and rolls back on any exception. `snapshot()` gives multi-statement reads a consistent view. Nothing slow, such as network I/O, happens inside a transaction: the HTTP response is written after commit.

## Idempotency behaviour

| Scenario | Result |
|---|---|
| New key | Executes, and the outcome is stored with the key |
| Same key, same request | Returns the original response (same `transaction_id`), with no new effect |
| Same key, different request | `409 idempotency_conflict` |
| Same key after a refusal (`insufficient_funds`, `balance_limit_exceeded`, `account_not_found`) | Returns the original refusal, even if funds have since arrived |
| Invalid input (`400`) | Not executed and not recorded, so the key stays free |
| Unexpected failure (`500`), busy (`503`) or a crash before commit | Fully rolled back and not recorded, so a retry really executes |
| Crash after commit, before the response | Committed; the retry returns the stored response |
| Simultaneous requests with one key | One executes. The others wait on the write lock, then replay its outcome |

The request is identified by a **SHA-256 hash of its canonical JSON** (operation, normalised account ids, amount; sorted keys, no whitespace). Each operation runs like this:

```
validate input                              outside the transaction
BEGIN IMMEDIATE
  look up key → replay, or 409 on hash mismatch
  SAVEPOINT → checks, balance updates, ledger row
     on a refusal: ROLLBACK TO SAVEPOINT     undoes any partial writes; no money moves
  INSERT idempotency (key, hash, status, body)
COMMIT                                       the outcome and its effects are durable together
```

A refusal is treated as a normal outcome, so the transaction **commits**: the balances are untouched, and the refusal is recorded under the key.

## Tests

| File | What it proves |
|---|---|
| `test_wallet.py` | New accounts start at zero. Deposits and transfers move money correctly. Overdrafts are refused with balances unchanged. Unknown accounts and self-transfers are rejected. Strict amount, id and key validation. Balance-limit refusals, including a refused credit undoing its debit. All idempotency scenarios. Every mutation has a ledger row. Reconciliation catches tampering. The ledger is append-only and accounts can't be deleted. Integer overflow is rejected at the database boundary. Schema constraints reject malformed rows. A failure after the debit rolls everything back and records no key. A busy database gives a clean, retryable error. Savepoint names are validated. Data and keys survive a restart. Concurrent first start initialises once. An old schema is refused. |
| `test_concurrency.py` | **Deterministic:** 10 accounts × 100,000 paise and 20 threads, each running a fixed list of 40 transfers plus 10 that must fail. The scenario is built so every outcome is the same under any thread interleaving, so the test asserts the **exact** final balance of every account, the 1,000,000 total, the ledger count and reconciliation. An observer thread reconciles continuously while the transfers run and must never see a mismatch. **Seeded stress:** 16 threads fight over 3 small accounts with many refusals; money is conserved. **Same key in parallel:** 20 simultaneous requests produce one mutation and identical responses. |
| `test_crash.py` | Real process crashes: a child process is killed with `os._exit` (no cleanup, like `kill -9`) inside the transaction, and again after commit but before returning. After restart: no trace in the first case, exactly one application plus a correct replay in the second. |
| `test_http.py` | Real endpoints on an ephemeral port: response envelopes, every status code in the table above, malformed and oversized bodies, content type, percent-decoded routing, `405` with `Allow`, and idempotent retries sent in parallel over HTTP. |

To check that the tests actually test something, I broke the code on purpose and confirmed they fail. Mutations tried: dropping the `balance >= amount` guard, using a deferred `BEGIN`, skipping the hash comparison, not recording refusals, skipping the ledger insert, accepting `bool` amounts, skipping the savepoint rollback, making credits unconditional, dropping the account-delete trigger, dropping the `typeof` guard, and not translating busy errors. Each one is caught.

Two mutations survive, both for a known reason:
- **Replacing the conditional debit with a read-modify-write** isn't caught, because `BEGIN IMMEDIATE` alone already prevents that race. The layers are deliberately redundant.
- **Running `reconcile()` outside `snapshot()`** isn't caught, because it is a single `SELECT`, which SQLite already reads from a consistent view. The snapshot matters only once a read spans several statements.

Final verification: the full suite passed 10 times in a row, and the concurrency and crash tests 20 more times on their own. The suite also passes under `python3 -I -S`, which excludes site-packages, and the package imports no third-party modules.

## Known limitations and future improvements

- No authentication or authorisation. Anyone who can reach the port can move money.
- SQLite allows one writer at a time, which caps throughput. Postgres with the same conditional `UPDATE` (or `SELECT … FOR UPDATE`, locking rows in id order) would scale writes.
- Idempotency keys are global and never expire. In practice they'd be scoped per client and pruned after about 24 h.
- No endpoint to read the ledger. The indexes are already in place for one.
- `total_balance()` sums every account, so it would overflow once roughly 9,000 accounts are each at the 10¹⁵ limit. That's acceptable at this scale.
- There's no schema migration: a database from an older schema version has to be moved aside.
