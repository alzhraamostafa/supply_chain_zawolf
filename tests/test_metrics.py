import os
import sqlite3
import tempfile

import pytest
from api.metrics_service import MetricsService, summarize_audit
from api.service import ApiService, Forbidden
from common.access import Principal

BUYER = Principal("alice", "factory-1", "buyer")
MANAGER = Principal("carol", "factory-1", "procurement_manager")
SUPPLIER = Principal("sa", "supplier-A", "supplier")

SCHEMA = """
CREATE TABLE dim_products (item_code TEXT);
CREATE TABLE materials (material_id INTEGER, material_name TEXT);
CREATE TABLE packaging_items (packaging_sku TEXT);
CREATE TABLE product_bom_items (item_code TEXT, material_id INTEGER, weight_fraction REAL);
CREATE TABLE product_packaging_items (item_code TEXT, packaging_sku TEXT);
CREATE TABLE fact_procurement_rfq (rfq_id INTEGER, rfq_date TEXT, supplier_id TEXT, material_sku_code TEXT,
    contracted_lead_time_days INTEGER, actual_delivered_lead_time_days INTEGER, supplier_quality_yield_rate REAL);
"""


def make_plant_db(path):
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO dim_products VALUES (?)", [("P1",), ("P2",)])
    con.executemany("INSERT INTO materials VALUES (?,?)", [(1, "Glycerin"), (2, "Carbomer")])
    con.executemany("INSERT INTO product_bom_items VALUES (?,?,?)", [("P1", 1, 1.0), ("P2", 2, 1.0)])
    con.executemany("INSERT INTO fact_procurement_rfq VALUES (?,?,?,?,?,?,?)",
                    [(i, f"2026-01-{i + 1:02d}", "S1", "Glycerin", 8, 8, 0.995) for i in range(5)])
    con.commit()
    con.close()


def test_audit_summary_groups_by_action_and_counts_security_events():
    entries = [
        {"action": "approval_requested:buy glycerin", "ts": "2026-11-29T10:00:00+00:00"},
        {"action": "approval_requested:buy carbomer", "ts": "2026-11-29T10:01:00+00:00"},
        {"action": "forbidden:read_audit", "ts": "2026-11-29T10:02:00+00:00"},
        {"action": "quote_access_denied", "ts": "2026-11-29T10:03:00+00:00"},
        {"action": "risk_assessed", "ts": "2026-11-29T10:04:00+00:00"},
        {"action": "delivery_assessed", "ts": "2026-11-29T10:05:00+00:00"},
    ]
    summary = summarize_audit(entries)
    assert summary["total"] == 6 and summary["by_action"]["approval_requested"] == 2
    assert summary["security_events"] == {"forbidden": 1, "quote_access_denied": 1}
    assert summary["activity"] == {"risk_assessments": 1, "delivery_assessments": 1}
    assert summary["last_event_at"] == "2026-11-29T10:05:00+00:00"
    assert summarize_audit([])["last_event_at"] is None


def test_only_managers_read_metrics_and_refusals_are_audited():
    svc = ApiService()
    metrics = MetricsService(svc)
    for who in (BUYER, SUPPLIER):
        with pytest.raises(Forbidden):
            metrics.collect(who)
    assert [e["action"] for e in svc.audit.entries()] == ["forbidden:read_metrics"] * 2


def test_counts_follow_what_happened():
    svc = ApiService()
    metrics = MetricsService(svc)
    first = svc.submit_approval(BUYER, "create_po", 100_000)
    svc.submit_approval(BUYER, "create_po", 2_000)
    svc.decide_approval(MANAGER, first["id"], True)
    svc.submit_quote(SUPPLIER, "factory-1", "Glycerin", 100.0)
    data = metrics.collect(MANAGER)
    assert data["approvals"] == {"pending": 1, "approved": 1, "rejected": 0}
    assert data["quotes"] == {"total": 1}
    assert data["audit"]["total"] == 4 and data["sandbox"] is True      # 2 requests, 1 approval, 1 quote
    assert data["risk"] is None                           # no plant database configured


def test_risk_levels_come_from_the_plant_database_and_a_broken_one_is_reported():
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "plant.db")
        make_plant_db(path)
        data = MetricsService(ApiService(plant_db_path=path)).collect(MANAGER)
    assert sum(data["risk"]["counts"].values()) == 2 and data["risk"]["stock_known_for"] == 0
    broken = MetricsService(ApiService(plant_db_path=os.path.join("no", "such", "plant.db"))).collect(MANAGER)
    assert broken["risk"] == {"error": "plant database unavailable"}


def test_reading_metrics_does_not_flood_the_audit_log():
    svc = ApiService()
    metrics = MetricsService(svc)
    metrics.collect(MANAGER)
    before = len(svc.audit.entries())
    metrics.collect(MANAGER)
    metrics.collect(MANAGER)
    assert len(svc.audit.entries()) == before