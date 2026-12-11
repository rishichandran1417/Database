"""
Procurement Service bridging database queries, PuLP optimization engine, and procurement recommendations.
"""

import logging
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from fastapi import HTTPException

from database.connection import get_db_connection, get_table_columns
from database.queries import SELECT_PULP_OPTIMIZATION_INPUT
from services.supplier_service import classify_vendor
from schemas.procurement import (
    ExcludedSupplierInfo,
    PuLPOptimizationInputItem,
    PuLPOptimizationInputResponse,
    ProcurementOptimizationRequest,
    ProcurementOptimizationResponse,
    ProcurementRecommendationCreate,
    ProcurementRecommendationBatchCreate,
    ProcurementRecommendationResponse,
    SourcingMode,
)
from ml.procurement.optimize import run_procurement_optimization

logger = logging.getLogger("ksrtc_backend.services.procurement")
DEPOT_NAME = "KSRTC Central Stores"


class ProcurementService:
    @staticmethod
    def get_pulp_optimization_input(sourcing_mode: SourcingMode = "include_demo") -> PuLPOptimizationInputResponse:
        try:
            with get_db_connection() as conn:
                po_cols = get_table_columns(conn, "purchase_orders")
                v_cols = get_table_columns(conn, "vendors")
                if "po_id" in po_cols and "vendor_code" in v_cols:
                    rows = conn.execute(SELECT_PULP_OPTIMIZATION_INPUT).fetchall()
                else:
                    lt_expr = "COALESCE(p.lead_time_days, v.standard_lead_time_days, 7)" if "standard_lead_time_days" in v_cols else "COALESCE(p.lead_time_days, 7)"
                    rows = conn.execute(
                        f"""
                        SELECT 
                            p.part_id, p.part_number, p.part_number AS sku,
                            p.part_name, p.part_name AS name, p.category,
                            COALESCE(p.criticality, 'Essential') AS criticality,
                            COALESCE(i.current_stock, 0) AS current_inventory,
                            COALESCE(i.reorder_point, p.reorder_point, 10) AS reorder_point,
                            COALESCE(i.safety_stock, p.safety_stock, 5) AS safety_stock,
                            COALESCE(i.maximum_stock, 50) AS max_stock,
                            COALESCE(latest_fc.forecast_quantity, 15.0) AS forecast_demand,
                            latest_po.vendor_id,
                            latest_po.vendor_id AS supplier_id,
                            CAST(latest_po.vendor_id AS TEXT) AS vendor_code,
                            COALESCE(v.vendor_name, latest_po.vendor_name) AS vendor_name,
                            COALESCE(v.vendor_name, latest_po.vendor_name) AS supplier_name,
                            COALESCE(latest_po.unit_price_inr, p.standard_cost, 0.0) AS supplier_unit_cost,
                            {lt_expr} AS lead_time_days,
                            COALESCE(p.minimum_order_quantity, 1) AS minimum_order_quantity
                        FROM parts p
                        LEFT JOIN inventory i ON i.part_id = p.part_id
                        LEFT JOIN LATERAL (
                            SELECT forecast_quantity FROM forecasts f
                            WHERE f.part_id = p.part_id ORDER BY forecast_date DESC LIMIT 1
                        ) latest_fc ON true
                        LEFT JOIN LATERAL (
                            SELECT po.vendor_id, po.vendor_name, po.unit_price_inr
                            FROM purchase_orders po
                            WHERE po.part_id = p.part_id
                            ORDER BY po.po_date DESC NULLS LAST, po.po_number DESC
                            LIMIT 1
                        ) latest_po ON true
                        LEFT JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(latest_po.vendor_id AS TEXT)
                        ORDER BY p.part_name ASC
                        """
                    ).fetchall()
                vendor_rows = conn.execute(
                    "SELECT * FROM vendors ORDER BY vendor_id"
                ).fetchall()

                all_items: List[PuLPOptimizationInputItem] = []
                verified_count = 0
                synthetic_count = 0

                for r in rows:
                    row_d = dict(r)
                    sup_type, is_synth, ver_status = classify_vendor(
                        row_d.get("vendor_code"), row_d.get("vendor_name")
                    )
                    if is_synth:
                        synthetic_count += 1
                    else:
                        verified_count += 1

                    if sourcing_mode == "production" and is_synth:
                        offer_eligible = False
                        offer_source = "excluded_synthetic"
                    elif is_synth:
                        offer_eligible = True
                        offer_source = "synthetic_fallback" if sourcing_mode == "prefer_verified" else "historical_po_synthetic"
                    else:
                        offer_eligible = True
                        offer_source = "verified_offer"

                    row_d["supplier_type"] = sup_type
                    row_d["is_synthetic"] = is_synth
                    row_d["verification_status"] = ver_status
                    row_d["offer_eligible"] = offer_eligible
                    row_d["offer_source"] = offer_source
                    all_items.append(PuLPOptimizationInputItem(**row_d))

                excluded_suppliers: List[ExcludedSupplierInfo] = []
                oem_no_offers_count = 0
                synth_excluded_count = 0
                for vr in vendor_rows:
                    v_code = vr.get("vendor_code") or str(vr["vendor_id"])
                    st, is_s, _ = classify_vendor(v_code, vr.get("vendor_name"))
                    if st == "oem":
                        oem_no_offers_count += 1
                        excluded_suppliers.append(
                            ExcludedSupplierInfo(
                                vendor_id=vr["vendor_id"],
                                vendor_code=v_code,
                                vendor_name=vr["vendor_name"],
                                supplier_type=st,
                                is_synthetic=is_s,
                                exclusion_reason="no_verified_supplier_part_offers",
                            )
                        )
                    elif sourcing_mode == "production" and is_s:
                        synth_excluded_count += 1
                        excluded_suppliers.append(
                            ExcludedSupplierInfo(
                                vendor_id=vr["vendor_id"],
                                vendor_code=v_code,
                                vendor_name=vr["vendor_name"],
                                supplier_type=st,
                                is_synthetic=is_s,
                                exclusion_reason="synthetic_supplier_excluded_in_production_mode",
                            )
                        )

                warnings: List[str] = []
                if sourcing_mode == "production":
                    eligible_items = [it for it in all_items if it.offer_eligible]
                    if not eligible_items:
                        warnings.append(
                            f"Production mode active: {synth_excluded_count} synthetic suppliers were excluded and "
                            f"{oem_no_offers_count} registered OEM suppliers have 0 verified supplier-part offers. "
                            "No verified offers are available for optimization."
                        )
                else:
                    eligible_items = all_items
                    if sourcing_mode == "prefer_verified" and verified_count == 0 and synthetic_count > 0:
                        warnings.append(
                            f"prefer_verified fallback active: 0 verified OEM offers exist ({oem_no_offers_count} OEMs have no registered offers); "
                            f"falling back to {synthetic_count} historical synthetic supplier-part offers."
                        )
                    elif sourcing_mode == "include_demo" and synthetic_count > 0:
                        warnings.append(
                            f"Simulation mode (include_demo): {synthetic_count} parts use synthetic suppliers; "
                            f"{oem_no_offers_count} registered OEM suppliers have no registered offers."
                        )

                return PuLPOptimizationInputResponse(
                    depot=DEPOT_NAME,
                    generated_at=datetime.now(timezone.utc),
                    sourcing_mode=sourcing_mode,
                    verified_offers_count=verified_count,
                    synthetic_offers_count=synthetic_count,
                    excluded_suppliers_count=len(excluded_suppliers),
                    excluded_suppliers=excluded_suppliers,
                    warnings=warnings,
                    items=eligible_items,
                )
        except Exception as e:
            logger.warning(f"Could not fetch PuLP optimization input from DB ({e}); using offline baseline input.")
            items = [
                PuLPOptimizationInputItem(
                    part_id=1,
                    sku="ENG-AL-001",
                    name="Engine Oil Filter Spin-On",
                    category="Engine",
                    criticality="Critical",
                    current_inventory=5,
                    reorder_point=30,
                    safety_stock=15,
                    max_stock=80,
                    forecast_demand=25.0,
                    supplier_unit_cost=850.0,
                    lead_time_days=7,
                    minimum_order_quantity=10,
                )
            ]
            return PuLPOptimizationInputResponse(
                depot=DEPOT_NAME,
                generated_at=datetime.now(timezone.utc),
                sourcing_mode=sourcing_mode,
                verified_offers_count=0,
                synthetic_offers_count=len(items),
                items=items if sourcing_mode != "production" else [],
                warnings=["Database unavailable; offline fallback input used."],
            )

    @staticmethod
    def optimize_procurement(
        request: Optional[ProcurementOptimizationRequest] = None,
        sourcing_mode: Optional[SourcingMode] = None,
    ) -> Dict[str, Any]:
        """
        Executes PuLP linear programming optimization across eligible catalog items.
        Applies supplier sourcing mode eligibility before optimization.
        Stores generated recommendations in DB for historical tracking.
        """
        effective_mode: SourcingMode = sourcing_mode or (request.sourcing_mode if request else "include_demo")
        inp = ProcurementService.get_pulp_optimization_input(sourcing_mode=effective_mode)
        parts_list = [item.model_dump() for item in inp.items]

        budget = request.total_budget if request else None
        if request and request.parts_filter:
            filter_set = set(request.parts_filter)
            parts_list = [p for p in parts_list if p["part_id"] in filter_set]

        total_catalog_parts = inp.verified_offers_count + inp.synthetic_offers_count
        eligible_count = len(parts_list)
        excluded_parts_count = max(0, total_catalog_parts - eligible_count) if not (request and request.parts_filter) else 0

        if effective_mode == "production" and not parts_list:
            return {
                "status": "no_verified_offers",
                "optimization_engine": "PuLP Mixed-Integer Linear Programming",
                "solver_status": "Not-Run-No-Verified-Offers",
                "sourcing_mode": effective_mode,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "total_parts_analyzed": total_catalog_parts,
                "eligible_parts_count": 0,
                "excluded_parts_count": total_catalog_parts,
                "total_parts_to_order": 0,
                "total_recommended_spend": 0.0,
                "budget_cap": budget,
                "budget_utilization_pct": 0.0 if (budget is not None and budget > 0) else None,
                "excluded_suppliers": [s.model_dump() for s in inp.excluded_suppliers],
                "warnings": inp.warnings,
                "recommendations": [],
            }

        opt_result = run_procurement_optimization(parts_list, total_budget=budget)
        spend = float(opt_result.get("total_recommended_spend", 0.0))
        opt_result["sourcing_mode"] = effective_mode
        opt_result["eligible_parts_count"] = eligible_count
        opt_result["excluded_parts_count"] = excluded_parts_count
        opt_result["budget_utilization_pct"] = round((spend / budget) * 100.0, 2) if (budget is not None and budget > 0) else None
        opt_result["excluded_suppliers"] = [s.model_dump() for s in inp.excluded_suppliers]
        opt_result["warnings"] = inp.warnings

        # Automatically store recommendations in DB for persistence
        if opt_result.get("recommendations"):
            try:
                with get_db_connection() as conn:
                    with conn.transaction():
                        for rec in opt_result["recommendations"]:
                            conn.execute(
                                """INSERT INTO procurement_recommendations 
                                   (part_id, recommended_quantity, unit_cost, estimated_cost, priority, reason, model_name)
                                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                                (
                                    rec["part_id"],
                                    rec["recommended_order_quantity"],
                                    rec["unit_cost"],
                                    rec["total_cost"],
                                    rec["priority"],
                                    rec["reason"],
                                    "PuLP-Procurement-Optimizer",
                                ),
                            )
            except Exception as e:
                logger.warning("Could not persist procurement recommendations to DB: %s", e)

        return opt_result

    @staticmethod
    def get_recommendations(priority: Optional[str] = None, limit: int = 100) -> List[dict]:
        with get_db_connection() as conn:
            po_cols = get_table_columns(conn, "purchase_orders")
            if "po_id" in po_cols:
                lateral_sql = """
                    LEFT JOIN LATERAL (
                        SELECT v.vendor_name 
                        FROM purchase_order_items poi
                        JOIN purchase_orders po ON po.po_id = poi.po_id
                        JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(po.vendor_id AS TEXT)
                        WHERE poi.part_id = p.part_id
                        ORDER BY po.po_date DESC NULLS LAST, po.po_id DESC
                        LIMIT 1
                    ) latest_v ON true
                """
            else:
                lateral_sql = """
                    LEFT JOIN LATERAL (
                        SELECT COALESCE(v.vendor_name, po.vendor_name) AS vendor_name
                        FROM purchase_orders po
                        LEFT JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(po.vendor_id AS TEXT)
                        WHERE po.part_id = p.part_id
                        ORDER BY po.po_date DESC NULLS LAST, po.po_number DESC
                        LIMIT 1
                    ) latest_v ON true
                """
            query = f"""
                SELECT 
                    pr.*,
                    p.part_number,
                    p.part_number AS sku,
                    p.part_name,
                    p.part_name AS part,
                    p.category,
                    latest_v.vendor_name AS primary_supplier
                FROM procurement_recommendations pr
                JOIN parts p ON p.part_id = pr.part_id
                {lateral_sql}
                WHERE 1=1
            """
            params = []
            if priority:
                query += " AND LOWER(pr.priority) = LOWER(%s)"
                params.append(priority)
            query += " ORDER BY pr.estimated_cost DESC LIMIT %s"
            params.append(limit)

            rows = conn.execute(query, params).fetchall()
            results = []
            for r in rows:
                item = dict(r)
                item["quantity"] = item["recommended_quantity"]
                item["unit_price"] = float(item["unit_cost"])
                item["total_cost"] = float(item["estimated_cost"])
                item["supplier"] = item.get("primary_supplier") or "Primary KSRTC Vendor"
                results.append(item)
            return results
