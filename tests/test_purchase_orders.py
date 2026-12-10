"""
Unit and integration tests for Purchase Orders pagination, filtering, and KPI summary endpoints.
"""

import os
from fastapi.testclient import TestClient
from main import app

client = TestClient(app)


def test_purchase_orders_pagination_validation():
    res_bad_limit = client.get("/api/v1/db/purchase-orders?limit=101")
    assert res_bad_limit.status_code == 422

    res_bad_offset = client.get("/api/v1/db/purchase-orders?offset=-1")
    assert res_bad_offset.status_code == 422


def test_purchase_orders_pagination_and_filters():
    if not os.getenv("DATABASE_URL"):
        return

    # Default page size 25
    res = client.get("/api/v1/db/purchase-orders")
    assert res.status_code == 200
    data = res.json()
    assert data["limit"] == 25
    assert data["offset"] == 0
    assert len(data["items"]) == 25
    assert data["total"] >= 20000
    assert data["has_more"] is True
    assert res.headers.get("X-Total-Count") == str(data["total"])
    assert res.headers.get("X-Request-ID")

    # Second page deterministic non-overlapping
    res_p2 = client.get("/api/v1/db/purchase-orders?limit=25&offset=25")
    assert res_p2.status_code == 200
    p2 = res_p2.json()
    ids_p1 = {item["po_id"] for item in data["items"]}
    ids_p2 = {item["po_id"] for item in p2["items"]}
    assert len(ids_p1 & ids_p2) == 0

    # Status filter
    res_open = client.get("/api/v1/db/purchase-orders?status=Open&limit=25&offset=0")
    assert res_open.status_code == 200
    open_data = res_open.json()
    assert open_data["total"] == 724
    assert len(open_data["items"]) == 25
    assert all(item["status"] == "Open" for item in open_data["items"])

    # Search by PO number
    first_po_num = data["items"][0]["po_number"]
    res_search = client.get(f"/api/v1/db/purchase-orders?search={first_po_num}")
    assert res_search.status_code == 200
    search_data = res_search.json()
    assert search_data["total"] >= 1
    assert any(item["po_number"] == first_po_num for item in search_data["items"])

    # Single PO lookup
    first_po_id = data["items"][0]["po_id"]
    res_single = client.get(f"/api/v1/db/purchase-orders/{first_po_id}")
    assert res_single.status_code == 200
    assert res_single.json()["po_id"] == first_po_id


def test_purchase_orders_summary_kpis():
    if not os.getenv("DATABASE_URL"):
        return

    res = client.get("/api/v1/db/purchase-orders/summary")
    assert res.status_code == 200
    summary = res.json()
    assert summary["total_orders"] >= 20000
    assert summary["received_orders"] >= 17614
    assert summary["partially_received_orders"] >= 1662
    assert summary["open_orders"] >= 724 + 1662
    assert summary["overdue_orders"] >= 0
    assert summary["total_expenditure"] > 0
    assert len(summary["status_breakdown"]) >= 3

    res_alias = client.get("/api/v1/db/purchase-orders/kpis")
    assert res_alias.status_code == 200
    assert res_alias.json()["total_orders"] == summary["total_orders"]
