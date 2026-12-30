import hashlib
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

import bcrypt
import httpx
import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator

# -----------------------------------------------------------------------------
# Structured JSON Logging
# -----------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("pesacore")

# -----------------------------------------------------------------------------
# Configuration (Zero Hardcoded Production Secrets)
# -----------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL")
UPSTASH_REDIS_REST_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_REDIS_REST_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
JWT_SECRET = os.getenv("JWT_SECRET") or secrets.token_hex(32)
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRE_MINUTES", "15"))
SEED_DEMO_DATA = os.getenv("SEED_DEMO_DATA", "true").lower() in ("1", "true", "yes")

DEFAULT_ALLOWED_ORIGINS = (
    "https://brandon7-j.github.io,"
    "http://localhost:5500,"
    "http://127.0.0.1:5500,"
    "http://localhost:8000,"
    "http://127.0.0.1:8000"
)
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS).split(",")
    if origin.strip()
]

USE_POSTGRES = False
psycopg2 = None
if DATABASE_URL and DATABASE_URL.startswith("postgres"):
    try:
        import psycopg2 as _pg
        from psycopg2.extras import RealDictCursor

        psycopg2 = _pg
        USE_POSTGRES = True
    except ImportError:
        USE_POSTGRES = False


# -----------------------------------------------------------------------------
# Exact Decimal Money Helpers (Zero Float Drift)
# -----------------------------------------------------------------------------
def money(value: Decimal | str | int) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def hash_pin(pin: str) -> str:
    return bcrypt.hashpw(pin.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_pin(pin: str, pin_hash: str) -> bool:
    return bcrypt.checkpw(pin.encode("utf-8"), pin_hash.encode("utf-8"))


def payload_sha256(sender: str, receiver: str, amount: Decimal) -> str:
    canonical = json.dumps(
        {"sender": sender, "receiver": receiver, "amount": f"{money(amount):.2f}"},
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# -----------------------------------------------------------------------------
# In-Memory Ledger & Chaos State (Replica & Local Fallback)
# -----------------------------------------------------------------------------
_lock = threading.Lock()
_primary_alive = True
_failover_active = False

_accounts = {
    "ACC-1001": {
        "owner": "Brandon",
        "balance": money("50000.00"),
        "pin_hash": hash_pin(os.getenv("DEMO_PIN_1001", "1234")),
    },
    "ACC-1002": {
        "owner": "KazzyGrid",
        "balance": money("120000.00"),
        "pin_hash": hash_pin(os.getenv("DEMO_PIN_1002", "5678")),
    },
    "ACC-9999": {
        "owner": "Vault_Admin",
        "balance": money("999999.00"),
        "pin_hash": hash_pin(os.getenv("DEMO_PIN_9999", "9999")),
    },
}
EXPECTED_SYSTEM_LIQUIDITY = sum((a["balance"] for a in _accounts.values()), Decimal("0.00"))

_idempotency_store = {}
_ledger = []
_rate_buckets = defaultdict(deque)
RATE_LIMIT_MAX = 15
RATE_LIMIT_WINDOW_SEC = 10


def _pg_conn():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)


def init_db():
    if not USE_POSTGRES:
        return
    with _pg_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    balance NUMERIC(14, 2) NOT NULL CHECK (balance >= 0),
                    pin_hash TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    idem_key TEXT PRIMARY KEY,
                    request_hash TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger (
                    id SERIAL PRIMARY KEY,
                    sender TEXT NOT NULL,
                    receiver TEXT NOT NULL,
                    amount NUMERIC(14, 2) NOT NULL,
                    idem_key TEXT,
                    engine TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT NOW()
                );
                """
            )
            # Safe idempotent schema evolution guards for existing databases
            cur.execute("ALTER TABLE accounts ADD COLUMN IF NOT EXISTS pin_hash TEXT;")
            cur.execute("ALTER TABLE idempotency_keys ADD COLUMN IF NOT EXISTS request_hash TEXT;")

            if SEED_DEMO_DATA:
                for acc_id, data in _accounts.items():
                    cur.execute(
                        """
                        INSERT INTO accounts (account_id, owner, balance, pin_hash)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (account_id) DO NOTHING;
                        """,
                        (acc_id, data["owner"], data["balance"], data["pin_hash"]),
                    )
        conn.commit()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if USE_POSTGRES:
        try:
            init_db()
            logger.info(json.dumps({"event": "db_initialized", "seed_demo_data": SEED_DEMO_DATA}))
        except Exception as exc:
            logger.warning(json.dumps({"event": "db_init_failed", "error": str(exc)}))
    yield


app = FastAPI(title="PesaCore Cloud API", version="2.1.0-ops", lifespan=lifespan)

# Strict CORS allowlist + expose X-Request-ID for frontend tracing
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def structured_logging_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    start = time.perf_counter()
    response = await call_next(request)
    latency_ms = round((time.perf_counter() - start) * 1000, 2)
    response.headers["X-Request-ID"] = request_id
    logger.info(
        json.dumps(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "latency_ms": latency_ms,
            }
        )
    )
    return response


security = HTTPBearer(auto_error=False)


# -----------------------------------------------------------------------------
# Distributed Rate Limiter (Upstash Redis REST + In-Memory Fallback)
# -----------------------------------------------------------------------------
def _check_upstash_rate_limit(ip: str) -> Optional[bool]:
    if not (UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN):
        return None
    key = f"pesacore:rl:{ip}"
    try:
        resp = httpx.post(
            f"{UPSTASH_REDIS_REST_URL}/pipeline",
            headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
            json=[["INCR", key], ["EXPIRE", key, RATE_LIMIT_WINDOW_SEC, "NX"]],
            timeout=2.0,
        )
        if resp.status_code == 200:
            count = int(resp.json()[0]["result"])
            return count <= RATE_LIMIT_MAX
    except Exception:
        return None
    return None


def check_rate_limit(request: Request):
    ip = request.client.host if request.client else "unknown"
    redis_allowed = _check_upstash_rate_limit(ip)
    if redis_allowed is False:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({RATE_LIMIT_MAX} req/{RATE_LIMIT_WINDOW_SEC}s). Blocked by Distributed Redis Shield.",
        )
    if redis_allowed is True:
        return

    now = time.time()
    with _lock:
        bucket = _rate_buckets[ip]
        while bucket and now - bucket[0] > RATE_LIMIT_WINDOW_SEC:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_MAX:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded ({RATE_LIMIT_MAX} req/{RATE_LIMIT_WINDOW_SEC}s). Blocked by PesaCore Shield.",
            )
        bucket.append(now)


# -----------------------------------------------------------------------------
# Short-Lived Signed JWT Auth
# -----------------------------------------------------------------------------
def issue_jwt(account_id: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": account_id,
        "iat": now,
        "exp": now + timedelta(minutes=JWT_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_authenticated_account(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> str:
    if not creds or creds.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Missing Bearer JWT token. Authenticate via /auth/login first.")
    try:
        claims = jwt.decode(creds.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return claims["sub"]
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="JWT token expired. Please log in again.")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid JWT signature.")


# -----------------------------------------------------------------------------
# Models
# -----------------------------------------------------------------------------
class LoginRequest(BaseModel):
    account_id: str = Field(..., examples=["ACC-1001"])
    pin: str = Field(..., min_length=4, max_length=12, examples=["1234"])


class TransferRequest(BaseModel):
    sender: str = Field(..., examples=["ACC-1001"])
    receiver: str = Field(..., examples=["ACC-1002"])
    amount: Decimal = Field(..., gt=Decimal("0"), examples=["150.50"])

    @field_validator("amount")
    @classmethod
    def quantize_amount(cls, v: Decimal) -> Decimal:
        q = money(v)
        if q <= Decimal("0.00"):
            raise ValueError("Amount must be greater than 0.00")
        return q


# -----------------------------------------------------------------------------
# Endpoints
# -----------------------------------------------------------------------------
@app.get("/")
def root():
    return {
        "service": "PesaCore Cloud API",
        "version": "2.1.0-ops",
        "status": "online",
        "docs": "/docs",
        "health": "/health",
        "audit": "/audit/reconcile",
    }


@app.get("/health")
def health():
    engine = "postgres-primary" if (USE_POSTGRES and _primary_alive) else (
        "replica-failover" if _failover_active else "memory-primary"
    )
    rl_mode = "upstash-redis" if (UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN) else "memory-fallback"
    return {
        "status": "ok",
        "version": "2.1.0-ops",
        "primary_alive": _primary_alive,
        "failover_active": _failover_active,
        "engine": engine,
        "rate_limiter": rl_mode,
        "seed_demo_data": SEED_DEMO_DATA,
        "cors_origins": ALLOWED_ORIGINS,
    }


@app.get("/audit/reconcile")
def reconcile_ledger():
    """Verify zero money creation/loss across all accounts."""
    total_balance = None
    ledger_count = 0
    engine_used = "memory-primary"

    if USE_POSTGRES and _primary_alive:
        try:
            with _pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT COALESCE(SUM(balance), 0) AS total FROM accounts;")
                    total_balance = money(cur.fetchone()["total"])
                    cur.execute("SELECT COUNT(*) AS cnt FROM ledger;")
                    ledger_count = int(cur.fetchone()["cnt"])
                    engine_used = "postgres-primary"
        except Exception:
            total_balance = None

    if total_balance is None:
        with _lock:
            total_balance = money(sum((a["balance"] for a in _accounts.values()), Decimal("0.00")))
            ledger_count = len(_ledger)
            engine_used = "replica-failover" if _failover_active else "memory-primary"

    discrepancy = money(total_balance - EXPECTED_SYSTEM_LIQUIDITY)
    balanced = discrepancy == Decimal("0.00")
    return {
        "status": "BALANCED" if balanced else "DISCREPANCY_DETECTED",
        "balanced": balanced,
        "total_balance": f"{total_balance:.2f}",
        "expected_liquidity": f"{EXPECTED_SYSTEM_LIQUIDITY:.2f}",
        "discrepancy": f"{discrepancy:.2f}",
        "ledger_entries": ledger_count,
        "engine": engine_used,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/auth/login")
def login(payload: LoginRequest):
    pin_hash = None
    owner = None

    if USE_POSTGRES and _primary_alive:
        try:
            with _pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT owner, pin_hash FROM accounts WHERE account_id = %s;",
                        (payload.account_id,),
                    )
                    row = cur.fetchone()
                    if row:
                        owner = row["owner"]
                        pin_hash = row["pin_hash"]
        except Exception:
            pin_hash = None

    if pin_hash is None:
        with _lock:
            acc = _accounts.get(payload.account_id)
            if acc:
                owner = acc["owner"]
                pin_hash = acc["pin_hash"]

    if not pin_hash or not verify_pin(payload.pin, pin_hash):
        raise HTTPException(status_code=401, detail="Invalid account_id or PIN.")

    token = issue_jwt(payload.account_id)
    return {
        "access_token": token,
        "token_type": "bearer",
        "account_id": payload.account_id,
        "owner": owner,
        "expires_in_minutes": JWT_EXPIRE_MINUTES,
    }


@app.get("/accounts")
def list_accounts():
    if USE_POSTGRES and _primary_alive:
        try:
            with _pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT account_id, owner, balance FROM accounts ORDER BY account_id;")
                    rows = [
                        {
                            "account_id": r["account_id"],
                            "owner": r["owner"],
                            "balance": f"{money(r['balance']):.2f}",
                        }
                        for r in cur.fetchall()
                    ]
            return {"engine": "postgres-primary", "accounts": rows}
        except Exception:
            pass
    with _lock:
        rows = [
            {
                "account_id": k,
                "owner": v["owner"],
                "balance": f"{money(v['balance']):.2f}",
            }
            for k, v in _accounts.items()
        ]
    return {"engine": "replica-failover" if _failover_active else "memory-primary", "accounts": rows}


@app.get("/ledger")
def get_ledger():
    if USE_POSTGRES and _primary_alive:
        try:
            with _pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT sender, receiver, amount, idem_key, engine, created_at FROM ledger ORDER BY id DESC LIMIT 20;"
                    )
                    rows = [
                        {
                            "sender": r["sender"],
                            "receiver": r["receiver"],
                            "amount": f"{money(r['amount']):.2f}",
                            "idem_key": r["idem_key"],
                            "engine": r["engine"],
                        }
                        for r in cur.fetchall()
                    ]
            return {"entries": rows}
        except Exception:
            pass
    with _lock:
        return {"entries": list(reversed(_ledger[-20:]))}


@app.post("/transfer", dependencies=[Depends(check_rate_limit)])
def transfer(
    payload: TransferRequest,
    auth_account: str = Depends(get_authenticated_account),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    if payload.sender == payload.receiver:
        raise HTTPException(status_code=400, detail="Sender and receiver cannot be the same.")

    if auth_account != payload.sender:
        raise HTTPException(
            status_code=403,
            detail=f"IDOR Blocked: Authenticated JWT ({auth_account}) cannot debit {payload.sender}.",
        )

    amount = money(payload.amount)
    req_hash = payload_sha256(payload.sender, payload.receiver, amount)

    if USE_POSTGRES and _primary_alive:
        try:
            with _pg_conn() as conn:
                with conn.cursor() as cur:
                    if idempotency_key:
                        cur.execute(
                            "SELECT request_hash, response_json FROM idempotency_keys WHERE idem_key = %s;",
                            (idempotency_key,),
                        )
                        cached = cur.fetchone()
                        if cached:
                            if cached["request_hash"] != req_hash:
                                raise HTTPException(
                                    status_code=422,
                                    detail="Idempotency key reused with different parameters.",
                                )
                            res = json.loads(cached["response_json"])
                            res["replayed"] = True
                            return res

                    first, second = sorted([payload.sender, payload.receiver])
                    cur.execute(
                        "SELECT account_id, balance FROM accounts WHERE account_id IN (%s, %s) ORDER BY account_id ASC FOR UPDATE;",
                        (first, second),
                    )
                    rows = {r["account_id"]: money(r["balance"]) for r in cur.fetchall()}

                    if payload.sender not in rows or payload.receiver not in rows:
                        raise HTTPException(status_code=404, detail="Account not found.")
                    if rows[payload.sender] < amount:
                        raise HTTPException(status_code=400, detail="Insufficient funds.")

                    cur.execute(
                        "UPDATE accounts SET balance = balance - %s WHERE account_id = %s;",
                        (amount, payload.sender),
                    )
                    cur.execute(
                        "UPDATE accounts SET balance = balance + %s WHERE account_id = %s;",
                        (amount, payload.receiver),
                    )
                    cur.execute(
                        "INSERT INTO ledger (sender, receiver, amount, idem_key, engine) VALUES (%s, %s, %s, %s, %s);",
                        (payload.sender, payload.receiver, amount, idempotency_key, "postgres-primary"),
                    )

                    result = {
                        "status": "committed",
                        "engine": "postgres-primary",
                        "sender": payload.sender,
                        "receiver": payload.receiver,
                        "amount": f"{amount:.2f}",
                        "idempotency_key": idempotency_key,
                        "replayed": False,
                    }
                    if idempotency_key:
                        cur.execute(
                            "INSERT INTO idempotency_keys (idem_key, request_hash, response_json) VALUES (%s, %s, %s);",
                            (idempotency_key, req_hash, json.dumps(result)),
                        )
                conn.commit()
                return result
        except HTTPException:
            raise
        except Exception:
            pass

    with _lock:
        if idempotency_key and idempotency_key in _idempotency_store:
            saved = _idempotency_store[idempotency_key]
            if saved["request_hash"] != req_hash:
                raise HTTPException(
                    status_code=422,
                    detail="Idempotency key reused with different parameters.",
                )
            res = dict(saved["response"])
            res["replayed"] = True
            return res

        if payload.sender not in _accounts or payload.receiver not in _accounts:
            raise HTTPException(status_code=404, detail="Account not found.")
        if _accounts[payload.sender]["balance"] < amount:
            raise HTTPException(status_code=400, detail="Insufficient funds.")

        _accounts[payload.sender]["balance"] = money(_accounts[payload.sender]["balance"] - amount)
        _accounts[payload.receiver]["balance"] = money(_accounts[payload.receiver]["balance"] + amount)
        engine_label = "replica-failover" if _failover_active else "memory-primary"

        _ledger.append(
            {
                "sender": payload.sender,
                "receiver": payload.receiver,
                "amount": f"{amount:.2f}",
                "idem_key": idempotency_key,
                "engine": engine_label,
            }
        )

        result = {
            "status": "committed",
            "engine": engine_label,
            "sender": payload.sender,
            "receiver": payload.receiver,
            "amount": f"{amount:.2f}",
            "idempotency_key": idempotency_key,
            "replayed": False,
        }
        if idempotency_key:
            _idempotency_store[idempotency_key] = {"request_hash": req_hash, "response": result}
        return result


# -----------------------------------------------------------------------------
# Chaos Engineering Endpoints
# -----------------------------------------------------------------------------
@app.post("/chaos/crash-primary")
def crash_primary():
    global _primary_alive, _failover_active
    _primary_alive = False
    _failover_active = True
    return {
        "event": "PRIMARY_DB_CRASHED",
        "message": "Primary database offline. Automatic failover to Replica engaged!",
        "engine": "replica-failover",
    }


@app.post("/chaos/recover-primary")
def recover_primary():
    global _primary_alive, _failover_active
    _primary_alive = True
    _failover_active = False
    return {
        "event": "PRIMARY_DB_RECOVERED",
        "message": "Primary database restored. Traffic routed back to Primary.",
        "engine": "postgres-primary" if USE_POSTGRES else "memory-primary",
    }


@app.post("/chaos/reset-rate-limit")
def reset_rate_limit():
    with _lock:
        _rate_buckets.clear()
    return {"status": "rate limits cleared"}
