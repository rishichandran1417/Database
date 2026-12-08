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
    assert data["total"] == 1000
    assert data["has_more"] is True
    assert res.headers.get("X-Total-Count") == "1000"
    assert res.headers.get("X-Request-ID")

    # Second page deterministic non-overlapping
    res_p2 = client.get("/api/v1/db/inventory?limit=25&offset=25")
    assert res_p2.status_code == 200
    p2 = res_p2.json()
    ids_p1 = {item["part_id"] for item in data["items"]}
    ids_p2 = {item["part_id"] for item in p2["items"]}
    assert len(ids_p1 & ids_p2) == 0

    # Category filter
    res_cat = client.get("/api/v1/db/inventory?category=Engine&limit=25&offset=0")
    assert res_cat.status_code == 200
    cat_data = res_cat.json()
    assert cat_data["total"] == 125
    assert len(cat_data["items"]) == 25
    assert all(item["category"] == "Engine" for item in cat_data["items"])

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
    assert empty_data["total"] == 1000
    assert empty_data["has_more"] is False
