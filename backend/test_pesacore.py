from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from fastapi.testclient import TestClient
from main import app, _accounts, _idempotency_store, _ledger, _rate_buckets, money

client = TestClient(app)


def setup_function():
    _rate_buckets.clear()
    _idempotency_store.clear()
    _ledger.clear()
    _accounts["ACC-1001"]["balance"] = money("50000.00")
    _accounts["ACC-1002"]["balance"] = money("120000.00")
    _accounts["ACC-9999"]["balance"] = money("999999.00")
    client.post("/chaos/recover-primary")


def get_jwt(account_id="ACC-1001", pin="1234"):
    r = client.post("/auth/login", json={"account_id": account_id, "pin": pin})
    assert r.status_code == 200
    return r.json()["access_token"]


def test_health_and_request_id_header():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert "X-Request-ID" in r.headers
    assert len(r.headers["X-Request-ID"]) >= 8


def test_rejects_unauthenticated_transfer():
    r = client.post("/transfer", json={"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "10.00"})
    assert r.status_code == 401


def test_decimal_precision_no_float_drift():
    token = get_jwt("ACC-1001", "1234")
    headers = {"Authorization": f"Bearer {token}"}

    r1 = client.post("/transfer", json={"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "0.10"}, headers=headers)
    r2 = client.post("/transfer", json={"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "0.20"}, headers=headers)
    assert r1.status_code == 200 and r2.status_code == 200
    assert _accounts["ACC-1001"]["balance"] == Decimal("49999.70")
    assert _accounts["ACC-1002"]["balance"] == Decimal("120000.30")


def test_idempotency_replay_and_payload_mismatch_422():
    token = get_jwt("ACC-1001", "1234")
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "idem-sec-001"}
    payload = {"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "500.00"}

    r1 = client.post("/transfer", json=payload, headers=headers)
    assert r1.status_code == 200
    assert r1.json()["replayed"] is False

    r2 = client.post("/transfer", json=payload, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["replayed"] is True

    tampered = {"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "5000.00"}
    r3 = client.post("/transfer", json=tampered, headers=headers)
    assert r3.status_code == 422


def test_idor_blocked_with_valid_jwt():
    token = get_jwt("ACC-1001", "1234")
    headers = {"Authorization": f"Bearer {token}"}
    r = client.post("/transfer", json={"sender": "ACC-9999", "receiver": "ACC-1001", "amount": "1000.00"}, headers=headers)
    assert r.status_code == 403
    assert "IDOR Blocked" in r.json()["detail"]


def test_insufficient_funds():
    token = get_jwt("ACC-1001", "1234")
    headers = {"Authorization": f"Bearer {token}"}
    r = client.post("/transfer", json={"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "9999999.00"}, headers=headers)
    assert r.status_code == 400


def test_rate_limit_blocks_storm():
    token = get_jwt("ACC-1001", "1234")
    headers = {"Authorization": f"Bearer {token}"}
    statuses = [
        client.post("/transfer", json={"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "1.00"}, headers=headers).status_code
        for _ in range(18)
    ]
    assert 429 in statuses


def test_chaos_failover():
    token = get_jwt("ACC-1001", "1234")
    headers = {"Authorization": f"Bearer {token}"}

    r_crash = client.post("/chaos/crash-primary")
    assert r_crash.status_code == 200
    assert r_crash.json()["engine"] == "replica-failover"

    r_tx = client.post("/transfer", json={"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "100.00"}, headers=headers)
    assert r_tx.status_code == 200
    assert r_tx.json()["engine"] == "replica-failover"


def test_concurrency_no_double_spend():
    """Fire 10 simultaneous full-balance transfers; exactly 1 must succeed."""
    token = get_jwt("ACC-1001", "1234")

    def attempt(idx: int):
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"race-key-{idx}",
        }
        return client.post(
            "/transfer",
            json={"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "50000.00"},
            headers=headers,
        ).status_code

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(attempt, range(10)))

    assert results.count(200) == 1
    assert results.count(400) == 9
    assert _accounts["ACC-1001"]["balance"] == Decimal("0.00")
    assert _accounts["ACC-1002"]["balance"] == Decimal("170000.00")


def test_audit_reconciliation_remains_balanced_after_transfers():
    token = get_jwt("ACC-1001", "1234")
    headers = {"Authorization": f"Bearer {token}"}
    client.post("/transfer", json={"sender": "ACC-1001", "receiver": "ACC-1002", "amount": "1234.56"}, headers=headers)

    audit = client.get("/audit/reconcile")
    assert audit.status_code == 200
    data = audit.json()
    assert data["balanced"] is True
    assert data["status"] == "BALANCED"
    assert data["discrepancy"] == "0.00"
    assert data["total_balance"] == "1169999.00"


def test_custom_request_id_echoed():
    r = client.get("/health", headers={"X-Request-ID": "trace-abc-999"})
    assert r.status_code == 200
    assert r.headers["X-Request-ID"] == "trace-abc-999"
