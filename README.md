# Wallet

A small wallet service. Accounts hold an integer balance in **paise**, and money moves between them over a JSON HTTP API. It uses only the Python 3.10+ standard library (`http.server`, `sqlite3`, `unittest`), with nothing to install.

```bash
python3 -m wallet        # serves http://127.0.0.1:8000, data in ./wallet.db
python3 -m unittest -v   # 42 tests, ~10 s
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
accounts    (id TEXT PK, balance INTEGER CHECK (typeof(balance)='integer' AND balance >= 0), created_at)
ledger      (id INTEGER PK, kind 'deposit'|'transfer', from_id → accounts, to_id → accounts,
             amount INTEGER CHECK (typeof(amount)='integer' AND amount > 0), created_at,
             CHECK (deposit ⇒ from_id IS NULL; transfer ⇒ from_id IS NOT NULL AND from_id <> to_id))
idempotency (key TEXT PK, request_hash TEXT, response_status INTEGER, response_body TEXT, created_at)
```

- **Balances are the current state. The ledger is the audit trail.** Every successful deposit or transfer writes exactly one ledger row in the same transaction. That is enough to rebuild any balance: `deposits + transfers in − transfers out`. `Wallet.reconcile()` checks this, and the tests run it after every scenario.
- **The ledger is append-only.** Triggers abort any `UPDATE` or `DELETE`. Idempotency records can't be updated either.
- **No floats.** SQLite silently turns integer overflow into a `REAL`. The `typeof(...)='integer'` checks reject that, and amounts are capped at 10¹² paise per operation, which keeps sums far from the 64-bit limit.
- `ledger.from_id` and `ledger.to_id` are indexed, for foreign-key checks and reconciliation.
- `PRAGMA user_version` stamps the schema version. A database file from an older schema is refused with a clear error instead of being half-used.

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
| 409 | `insufficient_funds`, `idempotency_conflict` |
| 411 | `length_required` (no `Content-Length`, or a chunked body) |
| 413 | `payload_too_large` (body over 16 KiB) |
| 415 | `unsupported_media_type` (body without `application/json`) |
| 500 | `internal_error` (details are logged, never returned) |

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
2. **A conditional debit:** `UPDATE accounts SET balance = balance - :amt WHERE id = :from AND balance >= :amt`. The check and the write are one statement. If `rowcount != 1`, the transfer is refused.
3. **`CHECK (balance >= 0)`** in the schema rejects a negative balance even if the code above were wrong.

All transaction boundaries live in `database.py`. `transaction()` commits when the block finishes and rolls back on any exception. `snapshot()` gives multi-statement reads a consistent view. Nothing slow, such as network I/O, happens inside a transaction: the HTTP response is written after commit.

## Idempotency behaviour

| Scenario | Result |
|---|---|
| New key | Executes, and the outcome is stored with the key |
| Same key, same request | Returns the original response (same `transaction_id`), with no new effect |
| Same key, different request | `409 idempotency_conflict` |
| Same key after a refusal (`insufficient_funds`, `account_not_found`) | Returns the original refusal, even if funds have since arrived |
| Invalid input (`400`) | Not executed and not recorded, so the key stays free |
| Unexpected failure (`500`) | Fully rolled back and not recorded, so a retry really executes |
| Simultaneous requests with one key | One executes. The others wait on the write lock, then replay its outcome |

The request is identified by a **SHA-256 hash of its canonical JSON** (operation, normalised account ids, amount; sorted keys, no whitespace). Each operation runs like this:

```
validate input                              outside the transaction
BEGIN IMMEDIATE
  look up key → replay, or 409 on hash mismatch
  SAVEPOINT → checks, balance updates, ledger row
     on a refusal: ROLLBACK TO SAVEPOINT     no money moves
  INSERT idempotency (key, hash, status, body)
COMMIT                                       the outcome and its effects are durable together
```

A refusal is treated as a normal outcome, so the transaction **commits**: the balances are untouched, and the refusal is recorded under the key.

## Tests

| File | What it proves |
|---|---|
| `test_wallet.py` | New accounts start at zero. Deposits and transfers move money correctly. Overdrafts are refused with balances unchanged. Unknown accounts and self-transfers are rejected. Strict amount, id and key validation. All idempotency scenarios. Every mutation has a ledger row. Reconciliation catches tampering. The ledger is append-only. Schema constraints reject malformed rows. A failure after the debit rolls everything back and records no key. Data and keys survive a restart. An old schema is refused. |
| `test_concurrency.py` | **Deterministic:** 10 accounts × 100,000 paise and 20 threads, each running a fixed list of 40 transfers plus 10 that must fail. The scenario is built so every outcome is the same under any thread interleaving, so the test asserts the **exact** final balance of every account, the 1,000,000 total, the ledger count and reconciliation. **Seeded stress:** 16 threads fight over 3 small accounts with many refusals; money is conserved. **Same key in parallel:** 20 simultaneous requests produce one mutation and identical responses. |
| `test_http.py` | Real endpoints on an ephemeral port: response envelopes, every status code in the table above, malformed and oversized bodies, content type, percent-decoded routing, `405` with `Allow`, and idempotent retries sent in parallel over HTTP. |

To check that the tests actually test something, I broke the code on purpose and confirmed they fail. Mutations tried: dropping the `balance >= amount` guard, using a deferred `BEGIN`, skipping the hash comparison, not recording refusals, skipping the ledger insert, accepting `bool` amounts, and skipping the savepoint rollback. Each one is caught. Replacing the conditional debit with a read-modify-write is *not* caught, because `BEGIN IMMEDIATE` alone already prevents that race. This is expected, since the layers are deliberately redundant.

## Known limitations and future improvements

- No authentication or authorisation. Anyone who can reach the port can move money.
- SQLite allows one writer at a time, which caps throughput. Postgres with the same conditional `UPDATE` (or `SELECT … FOR UPDATE`, locking rows in id order) would scale writes.
- Idempotency keys are global and never expire. In practice they'd be scoped per client and pruned after about 24 h.
- No endpoint to read the ledger. The indexes are already in place for one.
- A single balance can't go past about 9.2 × 10¹⁸ paise. The schema would reject such a deposit, and it would surface as a 500.
- There's no schema migration: a database from an older schema version has to be moved aside.

## License

Copyright (c) Swayam Gupta. Source-available and free to use for any purpose. You may change your own copy and send pull requests, but you may not copy the code into another project or use it to build a clone. See [LICENSE](LICENSE) for the full terms.
