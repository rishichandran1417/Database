"""
Unit tests for PuLP Procurement Optimization engine and API endpoints.
"""

from fastapi.testclient import TestClient
from main import app
from ml.procurement.optimize import run_procurement_optimization

client = TestClient(app)


def test_pulp_optimization_engine():
    mock_input = [
        {
            "part_id": 1,
            "part_number": "ENG-AL-001",
            "part_name": "Engine Oil Filter Spin-On",
            "category": "Engine",
            "criticality": "Critical",
            "current_inventory": 5,  # below safety stock of 15
            "safety_stock": 15,
            "reorder_point": 30,
            "max_stock": 80,
            "forecast_demand": 25.0,
            "supplier_unit_cost": 850.0,
            "supplier_id": 1,
            "supplier_name": "Ashok Leyland Spares",
            "lead_time_days": 7,
            "minimum_order_quantity": 10,
        },
        {
            "part_id": 2,
            "part_number": "BRK-AL-001",
            "part_name": "Brake Lining Set",
            "category": "Braking System",
            "criticality": "Critical",
            "current_inventory": 50,  # healthy inventory
            "safety_stock": 25,
            "reorder_point": 45,
            "max_stock": 120,
            "forecast_demand": 10.0,
            "supplier_unit_cost": 4500.0,
            "supplier_id": 2,
            "supplier_name": "TVS Brake Linings",
            "lead_time_days": 5,
            "minimum_order_quantity": 5,
        },
    ]

    res = run_procurement_optimization(mock_input)
    assert res["status"] in ("optimal", "evaluated")
    assert "PuLP" in res["optimization_engine"]
    assert res["total_parts_analyzed"] == 2
    assert res["total_parts_to_order"] >= 1

    # Eng filter is critical & below safety stock -> must be recommended for order
    recs = {r["part_id"]: r for r in res["recommendations"]}
    assert 1 in recs
    assert recs[1]["recommended_order_quantity"] >= 10  # MOQ constraint
    assert recs[1]["priority"] == "Critical"


def test_procurement_optimization_endpoints():
    res = client.get("/api/v1/db/procurement/optimization-input")
    assert res.status_code == 200
    data = res.json()
    assert "depot" in data
    assert "items" in data

    res_opt = client.post("/api/v1/db/procurement/optimize")
    assert res_opt.status_code == 200
    opt_data = res_opt.json()
    assert "optimization_engine" in opt_data
    assert "recommendations" in opt_data


def test_supplier_classification_and_performance_integrity():
    import os
    if not os.getenv("DATABASE_URL"):
        return

    # All vendors: 120 synthetic + 12 OEM = 132
    res_all = client.get("/api/v1/db/vendors")
    assert res_all.status_code == 200
    vendors = res_all.json()
    assert len(vendors) == 132

    oems = [v for v in vendors if v["supplier_type"] == "oem"]
    synths = [v for v in vendors if v["supplier_type"] == "synthetic"]
    assert len(oems) == 12
    assert len(synths) == 120

    # OEMs have 0 POs and must NOT expose fabricated ratings/lead times
    for oem in oems:
        assert oem["is_synthetic"] is False
        assert oem["verification_status"] == "registered_unverified_offers"
        assert oem["historical_po_count"] == 0
        assert oem["has_verified_offers"] is False
        assert oem["performance_status"] == "unavailable"
        assert oem["quality_inspection_status"] == "unavailable"
        assert oem["rating"] is None
        assert oem["on_time_delivery_rate"] is None
        assert oem["quality_rating"] is None
        assert oem["default_lead_time_days"] is None

    # Supplier-part offers in production vs include_demo
    res_sp_prod = client.get("/api/v1/db/supplier-parts?sourcing_mode=production")
    assert res_sp_prod.status_code == 200
    assert res_sp_prod.json() == []

    res_sp_demo = client.get("/api/v1/db/supplier-parts?sourcing_mode=include_demo")
    assert res_sp_demo.status_code == 200
    assert len(res_sp_demo.json()) == 1991


def test_procurement_sourcing_modes():
    import os
    if not os.getenv("DATABASE_URL"):
        return

    # Production mode must exclude synthetic suppliers and report no_verified_offers
    res_prod = client.post("/api/v1/db/procurement/optimize", json={"sourcing_mode": "production", "total_budget": 1000000})
    assert res_prod.status_code == 200
    prod = res_prod.json()
    assert prod["status"] == "no_verified_offers"
    assert prod["sourcing_mode"] == "production"
    assert prod["eligible_parts_count"] == 0
    assert prod["excluded_parts_count"] == 1000
    assert prod["total_parts_to_order"] == 0
    assert prod["total_recommended_spend"] == 0.0
    assert prod["recommendations"] == []
    assert len(prod["excluded_suppliers"]) == 132
    assert len(prod["warnings"]) >= 1

    # prefer_verified mode must fall back with explicit warning
    res_pref = client.post("/api/v1/db/procurement/optimize", json={"sourcing_mode": "prefer_verified"})
    assert res_pref.status_code == 200
    pref = res_pref.json()
    assert pref["sourcing_mode"] == "prefer_verified"
    assert pref["eligible_parts_count"] == 1000
    assert any("fallback" in w.lower() for w in pref["warnings"])


def test_pulp_v4_budget_scenarios():
    """Tests PuLP v4 MILP optimizer across ₹5L, ₹10L, and ₹15L budget scenarios."""
    sample_parts = [
        {
            "part_id": i,
            "part_number": f"PART-{i:04d}",
            "part_name": f"Test Spare Part {i}",
            "category": "Engine" if i % 2 == 0 else "Brake System",
            "criticality": "Critical" if i <= 3 else "High",
            "current_inventory": 2 if i <= 3 else 8,
            "safety_stock": 5,
            "reorder_point": 12,
            "max_stock": 60,
            "forecast_demand": 20.0,
            "supplier_unit_cost": 10000.0 + (i * 1500.0),
            "supplier_id": 1,
            "supplier_name": "KSRTC Synthetic Supplier 001",
            "lead_time_days": 7,
            "minimum_order_quantity": 5,
        }
        for i in range(1, 11)
    ]

    for budget in (500_000.0, 1_000_000.0, 1_500_000.0):
        res = run_procurement_optimization(sample_parts, total_budget=budget)
        assert res["status"] in ("optimal", "evaluated")
        assert res["total_recommended_spend"] <= budget or res["status"] == "evaluated"
        for rec in res["recommendations"]:
            assert isinstance(rec["recommended_order_quantity"], int)
            assert rec["recommended_order_quantity"] >= rec["minimum_order_quantity"]
