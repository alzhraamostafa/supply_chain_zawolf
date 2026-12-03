from fastapi.testclient import TestClient

from api.main import create_app
from api.service import ApiService


def who(user, org, role):
    return {"X-User-Id": user, "X-Org-Id": org, "X-Role": role}


BUYER = who("alice", "factory-1", "buyer")
MANAGER = who("carol", "factory-1", "procurement_manager")
SUPPLIER = who("sa", "supplier-A", "supplier")


def client():
    return TestClient(create_app(ApiService()))


def test_metrics_needs_a_manager():
    c = client()
    assert c.get("/metrics").status_code == 401
    assert c.get("/metrics", headers=BUYER).status_code == 403
    assert c.get("/metrics", headers=SUPPLIER).status_code == 403


def test_manager_gets_the_platform_numbers():
    c = client()
    c.post("/approvals", json={"action": "create_po", "amount_egp": 100000}, headers=BUYER)
    r = c.get("/metrics", headers=MANAGER)
    assert r.status_code == 200
    body = r.json()
    assert body["approvals"]["pending"] == 1 and body["sandbox"] is True
    assert {"approvals", "quotes", "audit", "risk", "generated_at"} <= set(body)