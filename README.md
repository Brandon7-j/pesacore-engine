# PesaCore Cloud v2.1

[![PesaCore CI](https://github.com/Brandon7-j/pesacore-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/Brandon7-j/pesacore-engine/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Production-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Neon%20ACID-4169E1?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-Upstash%20Rate%20Limit-DC382D?logo=redis&logoColor=white)

**PesaCore Cloud** is a hardened, cloud-native financial ledger API and interactive **Security, Audit & Chaos Engineering Dashboard**. Built to demonstrate production fintech engineering—preventing double-spending, floating-point drift, IDOR attacks, idempotency tampering, and database downtime—running entirely on zero-cost cloud infrastructure.

### Live Links
* **Interactive Operations Dashboard (GitHub Pages):** `https://brandon7-j.github.io/pesacore-engine/`
* **Live API & Swagger Docs (Render):** `https://pesacore-api.onrender.com/docs` *(update after Render deploy)*
* **Health & Failover Status:** `https://pesacore-api.onrender.com/health`
* **Real-Time Liquidity Audit:** `https://pesacore-api.onrender.com/audit/reconcile`

---

## System Architecture

```mermaid
flowchart LR
    Browser[User Browser] -->|Static UI| Pages[GitHub Pages: /frontend]
    Browser -->|HTTPS + Strict CORS + Bearer JWT| Render[Render Web Service: FastAPI]
    Render -->|Atomic INCR / EXPIRE| Redis[(Upstash Redis Rate Limiter)]
    Render -->|Ordered SELECT FOR UPDATE| Neon[(Neon PostgreSQL Primary)]
    Render -.->|Auto Failover on Crash| Replica[(Thread-Locked Replica)]
    CI[GitHub Actions CI] -->|pytest: 11 Security & Concurrency Tests| Repo[(GitHub Repository)]
```

---

## Production Security & Engineering Guarantees

| Engineering Area | Vulnerability Prevented | Production Implementation | Automated Verification |
| :--- | :--- | :--- | :--- |
| **Double-Spend Protection** | Concurrent race conditions creating money out of thin air | Deterministic ascending `SELECT ... FOR UPDATE` row locking in PostgreSQL + thread-locked replica | `test_concurrency_no_double_spend` (10 simultaneous full-balance threads -> `1 x 200`, `9 x 400`) |
| **Exact Financial Math** | Binary floating-point drift (`0.1 + 0.2 != 0.3`) | Python `Decimal` (`ROUND_HALF_UP`) + SQL `NUMERIC(14, 2)` | `test_decimal_precision_no_float_drift` |
| **Distributed Rate Limiting** | Multi-worker spam bypassing in-memory counters | Atomic Upstash Redis REST pipeline (`INCR` + `EXPIRE`, 15 req / 10s) with memory fallback | `test_rate_limit_blocks_storm` (`HTTP 429`) |
| **Auth & IDOR Defense** | Hardcoded tokens & cross-account debiting | Short-lived HS256 JWTs (`JWT_SECRET` env var) + `bcrypt` PIN hashing + subject-to-sender check | `test_rejects_unauthenticated_transfer` (`401`), `test_idor_blocked_with_valid_jwt` (`403`) |
| **Idempotency Integrity** | Duplicate charges on retries & silent payload tampering | `Idempotency-Key` cached alongside SHA-256 request payload hash | Replays identical retries (`replayed: true`); rejects mutated payloads with `HTTP 422` |
| **Strict CORS Policy** | Cross-origin requests from untrusted websites | Whitelisted `CORSMiddleware` locked to `https://brandon7-j.github.io` + local dev ports | Exposed in `/health` (`cors_origins`) |
| **Observability** | Blind debugging across distributed requests | Structured JSON latency logs + `X-Request-ID` header propagation on every request | `test_health_and_request_id_header`, `test_custom_request_id_echoed` |
| **Ledger Reconciliation** | Silent balance drift or lost funds | `GET /audit/reconcile` verifies `SUM(balances) == 1,169,999.00 KES` (`0.00` discrepancy) | `test_audit_reconciliation_remains_balanced_after_transfers` |
| **Chaos Resilience** | Total outage during primary DB failure | `/chaos/crash-primary` & `/chaos/recover-primary` demonstrate automatic replica failover | `test_chaos_failover` |
| **Safe Schema Evolution** | Redeploy crashes on existing tables | Idempotent `ADD COLUMN IF NOT EXISTS` guards + `SEED_DEMO_DATA` feature flag | Verified in FastAPI `lifespan` startup |

---

## 60-Second Interactive Demo Guide

Open the **Live Dashboard** (or `http://127.0.0.1:5500` locally) to verify every defense live:

| Demo Account | Owner | Starting Balance (KES) | Demo PIN (bcrypt hashed) |
| :--- | :--- | ---: | :--- |
| `ACC-1001` | Brandon | `50,000.00` | `1234` |
| `ACC-1002` | KazzyGrid | `120,000.00` | `5678` |
| `ACC-9999` | Vault_Admin | `999,999.00` | `9999` |

1. **Authenticate:** Click **Issue Short-Lived JWT** for `ACC-1001` (PIN `1234`).
2. **Test Idempotency:** Click **Send Transfer** twice without changing the key -> first commits, second logs `IDEMPOTENT REPLAY` with zero double-charge.
3. **Simulate Attacks:** Click **IDOR Attack (403)**, **Idempotency Tamper (422)**, and **Rate-Limit Storm (429)** and watch the live trace log with `[req:...]` IDs.
4. **Trigger Chaos Failover:** Click **Crash Primary DB** -> status turns amber `FAILOVER` and transfers continue via the replica. Click **Recover Primary DB** to restore primary routing.
5. **Verify Accounting:** Click **Run Financial Audit** -> confirms `BALANCED` with `0.00` discrepancy.

---

## API Reference

| Method | Endpoint | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | Public | Service metadata and endpoint discovery |
| `GET` | `/health` | Public | Live engine mode, failover state, rate limiter mode, and CORS origins |
| `POST` | `/auth/login` | Public | Verifies `bcrypt` PIN hash and issues a short-lived HS256 JWT |
| `GET` | `/accounts` | Public | Returns live account balances formatted as exact `Decimal` strings |
| `GET` | `/ledger` | Public | Returns the 20 most recent immutable ledger entries |
| `POST` | `/transfer` | `Bearer JWT` | Executes a row-locked, idempotent, rate-limited ACID transfer |
| `GET` | `/audit/reconcile` | Public | Audits total account balances against expected system liquidity |
| `POST` | `/chaos/crash-primary` | Public | Simulates primary database outage and engages replica failover |
| `POST` | `/chaos/recover-primary` | Public | Restores primary database routing |
| `POST` | `/chaos/reset-rate-limit` | Public | Clears local rate-limit buckets for repeat testing |

---

## Project Structure

```text
pesacore-engine/
├── .github/
│   └── workflows/
│       ├── ci.yml              # Automated pytest suite on every push/PR
│       └── pages.yml           # Auto-deploys ./frontend to GitHub Pages
├── backend/
│   ├── main.py                 # Hardened FastAPI ledger, JWT/bcrypt, Redis & Chaos engine
│   ├── test_pesacore.py        # 11 security, concurrency, audit & failover tests
│   └── requirements.txt        # Cross-platform dependencies (Windows + Linux/Render)
├── frontend/
│   └── index.html              # Single-file operations dashboard with cold-start auto-retry
├── .gitignore
└── README.md
```

---

## Environment Variables (Production Deployment on Render)

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `DATABASE_URL` | Yes (prod) | *(in-memory)* | Neon PostgreSQL connection string (`postgresql://...`) |
| `JWT_SECRET` | Yes (prod) | *(ephemeral random)* | 64-character hex signing key for HS256 JWTs |
| `UPSTASH_REDIS_REST_URL` | Optional | *(memory fallback)* | Upstash Redis REST endpoint for distributed rate limiting |
| `UPSTASH_REDIS_REST_TOKEN` | Optional | *(memory fallback)* | Upstash Redis REST bearer token |
| `ALLOWED_ORIGINS` | Optional | GitHub Pages + localhost | Comma-separated strict CORS allowlist |
| `JWT_EXPIRE_MINUTES` | Optional | `15` | Token lifetime in minutes |
| `SEED_DEMO_DATA` | Optional | `true` | Seeds demo accounts on fresh PostgreSQL startup |

---

## Local Development

### 1. Run the Backend API (Terminal 1)
```powershell
cd backend
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install --prefer-binary -r requirements.txt
pytest -v
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

### 2. Run the Frontend Dashboard (Terminal 2)
Because strict CORS blocks `file://` origins, serve the frontend over HTTP:
```powershell
cd frontend
python -m http.server 5500
```
Open **`http://127.0.0.1:5500`** for the dashboard and **`http://127.0.0.1:8000/docs`** for Swagger UI.

---

## Author

Built by **Brandon Ochieng** (`@Brandon7-j`) — Nairobi, Kenya.
