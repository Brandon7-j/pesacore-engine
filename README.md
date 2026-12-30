# PesaCore Cloud v2.1

[![PesaCore CI](https://github.com/Brandon7-j/pesacore-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/Brandon7-j/pesacore-engine/actions/workflows/ci.yml)

A hardened, cloud-ready financial ledger built with **FastAPI**, **PostgreSQL (Neon)**, **Upstash Redis**, and an interactive **Security, Audit & Chaos Engineering Dashboard**.

* **Live Dashboard (GitHub Pages):** `https://brandon7-j.github.io/pesacore-engine/`
* **Live API & Swagger Docs (Render):** `https://pesacore-api.onrender.com/docs` *(update with your Render URL once deployed)*

## System Architecture

```mermaid
flowchart LR
    Browser[Browser Dashboard] -->|HTTPS + Strict CORS| Pages[GitHub Pages: Frontend]
    Browser -->|Bearer JWT + Idempotency-Key| Render[Render Web Service: FastAPI]
    Render -->|Atomic INCR/EXPIRE| Redis[(Upstash Redis Rate Limiter)]
    Render -->|Ordered SELECT FOR UPDATE| Neon[(Neon PostgreSQL Primary)]
    Render -.->|Auto Failover on Crash| Replica[(Thread-Locked Replica)]
```

## Security Hardening & Operations Matrix

| Area | Production Implementation | Proof / Verification |
| :--- | :--- | :--- |
| **Double-Spend Protection** | Deterministic ascending `SELECT ... FOR UPDATE` row locking | `test_concurrency_no_double_spend` (10 simultaneous full-balance threads -> 1 x `200`, 9 x `400`) |
| **Zero Float Drift** | Python `Decimal` (`ROUND_HALF_UP`) + SQL `NUMERIC(14, 2)` | `test_decimal_precision_no_float_drift` (`0.10 + 0.20 == 0.30`) |
| **Distributed Rate Limiting** | Upstash Redis atomic pipeline (`INCR` + `EXPIRE`) with memory fallback | `test_rate_limit_blocks_storm` (`HTTP 429`) |
| **Auth & Secret Hygiene** | Short-lived HS256 JWTs (`JWT_SECRET` env var) + `bcrypt` PIN hashes | `/auth/login`, `test_idor_blocked_with_valid_jwt` (`HTTP 403`) |
| **Idempotency Integrity** | SHA-256 request payload hash stored alongside `Idempotency-Key` | Returns `HTTP 422` if key is reused with different parameters |
| **Strict CORS** | Whitelisted frontend origins only (no wildcard `*`) | Locked to `https://brandon7-j.github.io` + local dev ports |
| **Observability** | Structured JSON logs + `X-Request-ID` response header tracing | Verified on every endpoint + displayed in live UI log |
| **Ledger Reconciliation** | `GET /audit/reconcile` verifies total balances == system liquidity | 1-click **Run Financial Audit** button + `test_audit_reconciliation_remains_balanced_after_transfers` |
| **Cold-Start Resilience** | Auto-detects local vs Render URL and retries gracefully every 5s | Eliminates false offline flashes on free-tier hosting |

## Cloud Environment Variables (Render)

| Variable | Required | Purpose |
| :--- | :--- | :--- |
| `DATABASE_URL` | Yes (prod) | Neon PostgreSQL connection string |
| `JWT_SECRET` | Yes (prod) | Random 64-char hex secret for signing JWTs |
| `UPSTASH_REDIS_REST_URL` | Optional | Upstash Redis REST URL for distributed rate limiting |
| `UPSTASH_REDIS_REST_TOKEN` | Optional | Upstash Redis REST bearer token |
| `SEED_DEMO_DATA` | Optional | Set `true` for portfolio demo accounts, `false` for clean DB |
| `ALLOWED_ORIGINS` | Optional | Comma-separated CORS allowlist (defaults to GitHub Pages + localhost) |

## Run Locally

    # Terminal 1 — Backend API (Port 8000)
    cd backend
    python -m venv venv
    .\venv\Scripts\Activate.ps1
    pip install --prefer-binary -r requirements.txt
    pytest -v
    uvicorn main:app --reload --port 8000

    # Terminal 2 — Frontend Dashboard (Port 5500)
    cd frontend
    python -m http.server 5500
