# Wallet

A small wallet service. Accounts hold an integer balance in **paise**, and money moves between them over a JSON HTTP API. It uses only the Python 3.10+ standard library (`http.server`, `sqlite3`, `unittest`), so there is nothing to install.

```bash
python3 -m wallet        # serves on http://127.0.0.1:8000, data in ./wallet.db
python3 -m unittest -v   # runs the tests
```

`PORT`, `HOST` and `WALLET_DB` environment variables override the defaults.

## API

| Method | Path | Body | Result |
|---|---|---|---|
| POST | `/accounts` | – | `201 {"id", "balance": 0}` |
| GET | `/accounts/{id}` | – | `200 {"id", "balance"}` |
| POST | `/accounts/{id}/deposit` | `{"amount"}` | `200 {"id", "balance"}` |
| POST | `/transfers` | `{"from", "to", "amount"}` | `200 {"transfer_id", "from", "to", "amount"}` |

Errors look like `{"error": "<code>", "message": "..."}`:
`400 bad_request` (amount not a positive integer, same account), `404 not_found`, `409 insufficient_funds`, `422 idempotency_key_reused`.

Deposits and transfers accept an `Idempotency-Key` header.

```bash
A=$(curl -s -XPOST localhost:8000/accounts | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
B=$(curl -s -XPOST localhost:8000/accounts | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s -XPOST localhost:8000/accounts/$A/deposit -d '{"amount": 10000}'
curl -s -XPOST localhost:8000/transfers -H 'Idempotency-Key: t1' -d "{\"from\":\"$A\",\"to\":\"$B\",\"amount\":2500}"
curl -s localhost:8000/accounts/$B
```

## How it works

All the money rules are in `wallet/store.py`. `wallet/server.py` is a thin HTTP layer on top.

- **No overdrafts.** The debit is a single statement,
  `UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?`.
  If it updates no row, the transfer is refused. The check and the write are the same statement, so nothing can change the balance between them. A `CHECK (balance >= 0)` constraint on the table is a second safety net.
- **Atomic and serialised.** Each deposit or transfer runs in one `BEGIN IMMEDIATE` transaction. That takes SQLite's write lock up front, so concurrent writers queue (waiting up to a 30 s busy timeout) and never interleave. Debit, credit and ledger row commit together or not at all.
- **Idempotency.** The first outcome for a key is stored in the same transaction as the money movement. A refusal counts as an outcome. A retry with the same key and the same request gets that stored outcome back and changes nothing. If funds arrived in the meantime, a retried refused transfer is still refused. Reusing a key for a *different* request returns `422`.
- **Durability.** Data is kept in a SQLite file in WAL mode with `synchronous=FULL`, so a restart keeps balances and idempotency keys.
- **Audit trail.** A `ledger` table records every deposit and transfer.

## Tests

`tests/test_wallet.py` (12 tests, about 2 s):

- **Core:** a transfer that works, and a refused transfer that would go below zero (balances unchanged). Also checks that transferring the exact balance is allowed.
- **Idempotency:** a key sent twice moves the money once (deposit and transfer), a refusal is replayed, and reusing a key with a different request is rejected.
- **Concurrency:** 16 threads run 800 random transfers between 5 accounts, many of which get refused. The total across accounts stays the same and no balance goes negative. A second test sends 10 simultaneous retries with the same key, and the money moves once.
- **Persistence:** a new `Wallet` opened on the same file sees the balances and remembers the keys.
- **HTTP:** an end-to-end run against a real server on an ephemeral port, plus bad-input cases.

## Notes / where I stopped

- The brief asked for Codex. This was built with Claude Code (plan first, then implement), which I'm noting so the process is clear.
- I left out auth, account owners, currencies, pagination of the ledger and a read endpoint for the ledger, since they were out of scope.
- SQLite's single writer is the throughput ceiling. For real scale I'd move to Postgres with `SELECT … FOR UPDATE` (locking rows in a consistent id order to avoid deadlocks) or the same conditional `UPDATE`, and give idempotency keys an expiry.
