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


def test_flat_neon_purchase_order_and_summary_queries(monkeypatch):
    """Verifies get_purchase_orders, get_purchase_order, and get_purchase_order_summary against the flat Neon schema (no po_id)."""
    from contextlib import contextmanager
    import services.purchase_order_service as po_svc

    flat_po_cols = frozenset({
        "po_number", "po_date", "vendor_id", "vendor_name", "part_id", "part_name",
        "ordered_quantity", "unit_price_inr", "total_po_value_inr",
        "promised_delivery_date", "actual_delivery_receipt_date",
        "received_quantity", "rejected_quantity", "pending_quantity",
        "po_status", "grn_number", "delivery_lead_time_days",
        "rejection_reason", "ordering_cost_inr",
    })
    flat_vendor_cols = frozenset({
        "vendor_id", "vendor_name", "vendor_category", "contact_location",
        "parts_supplied", "contract_supplier_status", "standard_lead_time_days",
        "minimum_order_quantity", "maximum_supply_capacity", "payment_terms",
        "delivery_performance_rating", "quality_rejection_rate_pct",
        "contract_start_date", "contract_end_date",
    })

    sample_row = {
        "po_id": "KSPO-2021-0020000",
        "id": "KSPO-2021-0020000",
        "po_number": "KSPO-2021-0020000",
        "vendor_id": "VND00001",
        "supplier_id": "VND00001",
        "vendor_name": "KSRTC Synthetic Supplier 001",
        "supplier_name": "KSRTC Synthetic Supplier 001",
        "po_date": "2024-06-01",
        "order_date": "2024-06-01",
        "expected_delivery_date": "2024-06-10",
        "expected_date": "2024-06-10",
        "actual_delivery_date": "2024-06-09",
        "received_date": "2024-06-09",
        "status": "Received",
        "currency": "INR",
        "total_order_value": 15000.0,
        "total_value": 15000.0,
        "part_id": 101,
        "part_name": "Air Filter",
        "ordered_quantity": 10,
        "unit_price_inr": 1500.0,
        "total_po_value_inr": 15000.0,
        "received_quantity": 10,
        "pending_quantity": 0,
        "po_status": "Received",
        "_total_count": 1,
    }

    executed_sqls = []

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class FakeConn:
        def execute(self, sql, params=None):
            executed_sqls.append(sql)
            # Ensure po_id is never referenced as a table column on flat schema
            assert "po.po_id" not in sql, f"Unexpected po.po_id in SQL: {sql}"
            if "FROM purchase_orders" in sql and "GROUP BY" in sql:
                return FakeResult([{"status": "Received", "count": 1, "total_value": 15000.0}])
            if "COUNT(*) AS total_orders" in sql:
                return FakeResult([{
                    "total_orders": 1, "open_orders": 0, "draft_orders": 0,
                    "ordered_orders": 0, "partially_received_orders": 0,
                    "received_orders": 1, "cancelled_orders": 0,
                    "overdue_orders": 0, "on_time_deliveries": 1,
                    "with_actual_delivery": 1, "total_expenditure": 15000.0,
                    "open_orders_value": 0.0,
                }])
            return FakeResult([sample_row])

    @contextmanager
    def fake_conn():
        yield FakeConn()

    monkeypatch.setattr(po_svc, "get_db_connection", fake_conn)
    monkeypatch.setattr(
        po_svc,
        "get_table_columns",
        lambda conn, tbl: flat_po_cols if tbl == "purchase_orders" else flat_vendor_cols,
    )

    res_list = client.get("/api/v1/db/purchase-orders?limit=25&offset=0&status=Received&search=KSPO")
    assert res_list.status_code == 200
    body = res_list.json()
    assert body["total"] == 1
    assert body["items"][0]["po_number"] == "KSPO-2021-0020000"
    assert body["items"][0]["poDate"] == "2024-06-01"
    assert len(body["items"][0]["items"]) == 1

    res_detail = client.get("/api/v1/db/purchase-orders/KSPO-2021-0020000")
    assert res_detail.status_code == 200
    assert res_detail.json()["po_number"] == "KSPO-2021-0020000"

    res_sum = client.get("/api/v1/db/purchase-orders/summary")
    assert res_sum.status_code == 200
    assert res_sum.json()["total_orders"] == 1
    assert res_sum.json()["total_expenditure"] == 15000.0
    assert len(executed_sqls) >= 4
