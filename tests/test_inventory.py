"""
Unit tests for Inventory and Parts Catalog endpoints & models.
"""

from fastapi.testclient import TestClient
from main import app
from schemas.inventory import PartCreate, InventoryUpdate

client = TestClient(app)


def test_root_and_openapi():
    response = client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"

    spec_response = client.get("/openapi.json")
    assert spec_response.status_code == 200
    paths = spec_response.json()["paths"]
    assert "/api/v1/db/parts" in paths
    assert "/api/v1/db/inventory" in paths


def test_part_model_validation():
    part = PartCreate(
        part_number="TEST-AIR-001",
        part_name="Test Heavy Duty Air Filter",
        category="Engine",
        standard_cost=1500.0,
        criticality="Critical",
        minimum_order_quantity=5,
        reorder_point=10,
        safety_stock=5,
    )
    assert part.part_number == "TEST-AIR-001"
    assert part.sku == "TEST-AIR-001"
    assert part.standard_cost == 1500.0
    assert part.unit_cost == 1500.0


def test_inventory_update_model():
    up = InventoryUpdate(current_stock=25, maximum_stock=100)
    assert up.current_stock == 25
    assert up.maximum_stock == 100


def test_inventory_pagination_validation():
    res_bad_limit = client.get("/api/v1/db/inventory?limit=101")
    assert res_bad_limit.status_code == 422

    res_bad_offset = client.get("/api/v1/db/inventory?offset=-1")
    assert res_bad_offset.status_code == 422


def test_inventory_pagination_and_filters():
    import os
    if not os.getenv("DATABASE_URL"):
        return

    # Default page size 25
    res = client.get("/api/v1/db/inventory")
    assert res.status_code == 200
    data = res.json()
    assert data["limit"] == 25
    assert data["offset"] == 0
    assert len(data["items"]) == 25
    total = data["total"]
    assert total > 0
    assert data["has_more"] is True
    assert res.headers.get("X-Total-Count") == str(total)
    assert res.headers.get("X-Request-ID")

    # Second page deterministic non-overlapping
    res_p2 = client.get("/api/v1/db/inventory?limit=25&offset=25")
    assert res_p2.status_code == 200
    p2 = res_p2.json()
    ids_p1 = {item["part_id"] for item in data["items"]}
    ids_p2 = {item["part_id"] for item in p2["items"]}
    assert len(ids_p1 & ids_p2) == 0

    # Category filter
    first_cat = data["items"][0]["category"]
    res_cat = client.get(f"/api/v1/db/inventory?category={first_cat}&limit=25&offset=0")
    assert res_cat.status_code == 200
    cat_data = res_cat.json()
    assert 0 < cat_data["total"] <= total
    assert len(cat_data["items"]) <= 25
    assert all(item["category"] == first_cat for item in cat_data["items"])

    # Search filter
    first_sku = data["items"][0]["part_number"]
    res_search = client.get(f"/api/v1/db/inventory?search={first_sku}")
    assert res_search.status_code == 200
    search_data = res_search.json()
    assert search_data["total"] >= 1
    assert any(item["part_number"] == first_sku for item in search_data["items"])

    # Offset beyond total
    res_empty = client.get("/api/v1/db/inventory?limit=25&offset=5000")
    assert res_empty.status_code == 200
    empty_data = res_empty.json()
    assert empty_data["items"] == []
    assert empty_data["total"] == total
    assert empty_data["has_more"] is False


def test_dynamic_inventory_calculations_and_stock_change(monkeypatch):
    """
    Verifies Safety Stock, Reorder Point, Days of Supply, and Stock Status are dynamically
    calculated from XGBoost forecast + demand variability + lead time + service level,
    missing inputs return Unavailable (no fake values), and changing ONLY current_stock
    updates Days of Supply and Status while forecast demand stays constant.
    """
    from contextlib import contextmanager
    import services.inventory_service as inv_svc

    stock_state = {"current_stock": 120}

    def make_inv_row(part_id, stock, lead_time):
        return {
            "id": part_id,
            "inventory_id": part_id,
            "part_id": part_id,
            "part_number": f"PART-{part_id:04d}",
            "sku": f"PART-{part_id:04d}",
            "part_name": f"Test Part {part_id}",
            "name": f"Test Part {part_id}",
            "part": f"Test Part {part_id}",
            "category": "Engine",
            "sub_category": None,
            "criticality": "Critical",
            "standard_cost": 500.0,
            "unit_cost": 500.0,
            "average_unit_cost": 500.0,
            "current_stock": stock,
            "quantity": stock,
            "currentStock": stock,
            "reserved_stock": 0,
            "available_stock": stock,
            "stock_in_transit": 0,
            "annual_demand": 1800.0,
            "annualDemand": 1800.0,
            "lead_time_days": lead_time,
            "leadTimeDays": lead_time,
            "reorder_point": 10,  # legacy DB column must NOT be used
            "reorderPoint": 10,
            "safety_stock": 5,    # legacy DB column must NOT be used
            "safetyStock": 5,
            "maximum_stock": 200,
            "max_stock": 200,
            "maxStock": 200,
            "inventory_value": stock * 500.0,
            "last_receipt_date": None,
            "last_issue_date": None,
            "last_updated": None,
            "updated_at": None,
            "_total_count": 2,
        }

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class FakeConn:
        def execute(self, sql, params=None):
            if "FROM parts p" in sql:
                return FakeResult([
                    make_inv_row(1, stock_state["current_stock"], 9),
                    make_inv_row(2, 50, None),  # missing lead_time_days
                ])
            return FakeResult([])

    @contextmanager
    def fake_conn():
        yield FakeConn()

    monkeypatch.setattr(inv_svc, "get_db_connection", fake_conn)
    monkeypatch.setattr(
        inv_svc,
        "_fetch_dynamic_forecast_inputs",
        lambda conn, pids: {
            1: {
                "avg_daily_forecast": 5.0,     # 30d = 150
                "monthly_forecast": 150.0,
                "hist_daily_std": 2.0,
                "service_level_pct": 95.0,
                "z_score": 1.645,
            },
            2: {},  # missing forecast + lead time
        },
    )

    # 1. Initial load: current_stock=120, avg_daily=5.0, std=2.0, L=9, z=1.645
    # safety_stock = ceil(1.645 * 2.0 * sqrt(9)) = ceil(9.87) = 10
    # reorder_point = ceil(5.0 * 9) + 10 = 45 + 10 = 55
    # daysOfSupply = 120 / 5.0 = 24.0
    res1 = client.get("/api/v1/db/inventory?limit=25&offset=0")
    assert res1.status_code == 200
    assert res1.headers.get("Cache-Control") == "no-store"
    items1 = res1.json()["items"]

    p1 = items1[0]
    assert p1["safety_stock"] == 10
    assert p1["reorder_point"] == 55
    assert p1["daysOfSupply"] == 24.0
    assert p1["status"] == "Healthy"
    assert p1["forecast_demand_30d"] == 150.0
    assert p1["avg_daily_forecast_demand"] == 5.0
    assert p1["demand_variability_source"] == "historical_zero_filled_daily_issues"
    assert p1["service_level_source"] == "part_parameters"
    assert p1["calculation_status"] == "ok"
    assert p1["is_read_only"] is True

    # Part 2 has missing inputs -> must NOT invent 5/10 or qty/3
    p2 = items1[1]
    assert p2["safety_stock"] is None
    assert p2["reorder_point"] is None
    assert p2["daysOfSupply"] is None
    assert p2["status"] == "Unavailable"
    assert p2["demand_variability_source"] == "unavailable"
    assert p2["service_level_source"] == "default_95_pct_assumption"
    assert p2["calculation_status"] == "missing_inputs"
    assert "xgboost_forecast_demand" in p2["missing_inputs"]
    assert "lead_time_days" in p2["missing_inputs"]

    # Dynamic status filtering + pagination
    res_unavail = client.get("/api/v1/db/inventory?status=Unavailable&limit=1&offset=0")
    assert res_unavail.status_code == 200
    u_data = res_unavail.json()
    assert u_data["total"] == 1
    assert u_data["has_more"] is False
    assert u_data["items"][0]["part_id"] == 2

    res_page = client.get("/api/v1/db/inventory?limit=1&offset=1")
    assert res_page.status_code == 200
    assert res_page.json()["limit"] == 1
    assert res_page.json()["offset"] == 1

    # 2. Simulate manual Neon edit of ONLY current_stock: 120 -> 8
    stock_state["current_stock"] = 8
    res2 = client.get("/api/v1/db/inventory?limit=25&offset=0")
    assert res2.status_code == 200
    p1_after = res2.json()["items"][0]
    assert p1_after["current_stock"] == 8
    assert p1_after["daysOfSupply"] == 1.6  # 8 / 5.0
    assert p1_after["status"] == "Critical"  # 8 <= 10
    # Forecast demand, safety stock, and reorder point stay based on usage/forecast data
    assert p1_after["forecast_demand_30d"] == 150.0
    assert p1_after["safety_stock"] == 10
    assert p1_after["reorder_point"] == 55

    # Dynamic Critical filter reflects updated stock immediately
    res_crit = client.get("/api/v1/db/inventory?status=Critical&limit=25&offset=0")
    assert res_crit.status_code == 200
    assert res_crit.json()["total"] == 1
    assert res_crit.json()["items"][0]["part_id"] == 1
