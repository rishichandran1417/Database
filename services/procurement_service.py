"""
Procurement Service bridging Neon database queries, PuLP + HiGHS optimization engine,
and procurement recommendations.
"""

import logging
import math
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from fastapi import HTTPException

from database.connection import get_db_connection, get_table_columns
from schemas.procurement import (
    PuLPOptimizationInputItem,
    PuLPOptimizationInputResponse,
    ProcurementOptimizationRequest,
    SourcingMode,
)
from ml.procurement.optimize import run_procurement_optimization

logger = logging.getLogger("ksrtc_backend.services.procurement")
DEPOT_NAME = "KSRTC Central Stores"


def _calc_lead_time_demand(daily_forecasts: List[float], lead_time_days: int) -> float:
    """
    Sums demand_forecast over lead_time_days.
    If lead_time_days exceeds the stored forecast horizon, extends with the average daily forecast.
    """
    if not daily_forecasts or lead_time_days <= 0:
        return 0.0
    k = len(daily_forecasts)
    if lead_time_days <= k:
        return float(sum(daily_forecasts[:lead_time_days]))
    avg_daily = float(sum(daily_forecasts)) / float(k)
    return float(sum(daily_forecasts)) + float(lead_time_days - k) * avg_daily


class ProcurementService:
    @staticmethod
    def _load_neon_optimization_bundle(parts_filter: Optional[List[int]] = None) -> Dict[str, Any]:
        """
        Loads real Neon data from inventory, parts, part_parameters, vendors,
        demand_forecast, purchase_orders, and manufacturer_part_offers without
        any vendor/synthetic filtering.
        """
        with get_db_connection() as conn:
            part_rows = conn.execute(
                """
                SELECT
                    p.part_id,
                    p.part_number,
                    p.part_name,
                    p.category,
                    COALESCE(p.criticality, 'Standard') AS criticality,
                    COALESCE(i.current_stock, 0) AS current_stock,
                    COALESCE(i.stock_in_transit, 0) AS stock_in_transit,
                    COALESCE(i.reorder_point, p.reorder_point, 0) AS reorder_point,
                    COALESCE(i.safety_stock, p.safety_stock, 0) AS safety_stock,
                    COALESCE(i.maximum_stock, 50) AS maximum_stock,
                    pp.primary_vendor_id,
                    pp.secondary_vendor_id,
                    COALESCE(pp.target_service_level_pct, 95.0) AS target_service_level_pct
                FROM parts p
                JOIN inventory i ON i.part_id = p.part_id
                LEFT JOIN part_parameters pp ON pp.part_id = p.part_id
                ORDER BY p.part_id ASC
                """
            ).fetchall()

            vendor_rows = conn.execute(
                """
                SELECT
                    CAST(vendor_id AS TEXT) AS vendor_id,
                    vendor_name,
                    COALESCE(standard_lead_time_days, 7) AS standard_lead_time_days,
                    COALESCE(minimum_order_quantity, 1) AS minimum_order_quantity
                FROM vendors
                """
            ).fetchall()
            vendors_by_id = {str(v["vendor_id"]): dict(v) for v in vendor_rows}

            # Daily demand_forecast per part (latest model_version)
            fc_rows = conn.execute(
                """
                WITH latest_ver AS (
                    SELECT model_version
                    FROM demand_forecast
                    ORDER BY created_at DESC
                    LIMIT 1
                )
                SELECT part_id, forecast_date, forecast_qty
                FROM demand_forecast
                WHERE model_version = (SELECT model_version FROM latest_ver)
                ORDER BY part_id ASC, forecast_date ASC
                """
            ).fetchall()
            fc_by_part: Dict[int, List[float]] = {}
            for fr in fc_rows:
                fc_by_part.setdefault(int(fr["part_id"]), []).append(max(0.0, float(fr["forecast_qty"] or 0.0)))

            # Latest purchase_orders.unit_price_inr per (part_id, vendor_id)
            po_rows = conn.execute(
                """
                SELECT DISTINCT ON (part_id, CAST(vendor_id AS TEXT))
                    part_id,
                    CAST(vendor_id AS TEXT) AS vendor_id,
                    unit_price_inr
                FROM purchase_orders
                WHERE part_id IS NOT NULL
                  AND vendor_id IS NOT NULL
                  AND unit_price_inr IS NOT NULL
                  AND unit_price_inr > 0
                ORDER BY part_id, CAST(vendor_id AS TEXT), po_date DESC NULLS LAST, po_number DESC
                """
            ).fetchall()
            po_price_map: Dict[tuple, float] = {
                (int(r["part_id"]), str(r["vendor_id"])): float(r["unit_price_inr"])
                for r in po_rows
            }

            # Manufacturer offers (MFR00001 - MFR00012) read directly from manufacturer_part_offers
            mfr_offers_by_part: Dict[int, List[Dict[str, Any]]] = {}
            try:
                mfr_rows = conn.execute(
                    """
                    SELECT
                        m.part_id,
                        CAST(m.vendor_id AS TEXT) AS vendor_id,
                        m.unit_price_inr,
                        m.lead_time_days,
                        m.moq,
                        m.terms_source,
                        v.vendor_name
                    FROM manufacturer_part_offers m
                    JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(m.vendor_id AS TEXT)
                    WHERE CAST(m.vendor_id AS TEXT) LIKE 'MFR%%'
                    ORDER BY m.part_id ASC, m.unit_price_inr ASC
                    """
                ).fetchall()
                for mr in mfr_rows:
                    mfr_offers_by_part.setdefault(int(mr["part_id"]), []).append(dict(mr))
            except Exception as e:
                logger.debug("manufacturer_part_offers lookup notice: %s", e)

        filter_set = set(parts_filter) if parts_filter else None
        eligible_parts: List[Dict[str, Any]] = []
        input_items: List[PuLPOptimizationInputItem] = []

        for r in part_rows:
            pid = int(r["part_id"])
            if filter_set is not None and pid not in filter_set:
                continue

            curr_stock = int(r["current_stock"] or 0)
            in_transit = int(r["stock_in_transit"] or 0)
            eff_stock = curr_stock + in_transit
            rop = int(r["reorder_point"] or 0)
            safety = int(r["safety_stock"] or 0)
            daily_fc = fc_by_part.get(pid, [])

            candidate_offers: List[Dict[str, Any]] = []
            seen_vendors = set()

            # 1. Primary and secondary vendors from part_parameters
            for vid_raw in (r["primary_vendor_id"], r["secondary_vendor_id"]):
                if not vid_raw:
                    continue
                vid = str(vid_raw).strip()
                if vid in seen_vendors:
                    continue
                v_meta = vendors_by_id.get(vid)
                price = po_price_map.get((pid, vid))
                if not v_meta or price is None or price <= 0:
                    continue
                seen_vendors.add(vid)
                lt_days = max(1, int(v_meta["standard_lead_time_days"] or 7))
                moq = max(1, int(v_meta["minimum_order_quantity"] or 1))
                lt_demand = _calc_lead_time_demand(daily_fc, lt_days)
                if eff_stock - lt_demand < safety:
                    raw_need = max(0.0, lt_demand + safety - eff_stock)
                    order_qty = int(math.ceil(raw_need / float(moq)) * moq) if raw_need > 0 else 0
                    if order_qty > 0:
                        risk = max(0.0, (safety - (eff_stock - lt_demand)) / max(1.0, float(safety)))
                        candidate_offers.append({
                            "vendor_id": vid,
                            "vendor_name": v_meta["vendor_name"],
                            "unit_price_inr": round(price, 2),
                            "lead_time_days": lt_days,
                            "moq": moq,
                            "lead_time_demand": round(lt_demand, 2),
                            "order_qty": order_qty,
                            "offer_cost": round(order_qty * price, 2),
                            "stockout_risk": risk,
                            "is_illustrative": False,
                        })

            # 2. Manufacturer offers from manufacturer_part_offers (MFR00001 - MFR00012)
            for mo in mfr_offers_by_part.get(pid, []):
                vid = str(mo["vendor_id"]).strip()
                if vid in seen_vendors:
                    continue
                price = float(mo["unit_price_inr"] or 0.0)
                if price <= 0:
                    continue
                seen_vendors.add(vid)
                lt_days = max(1, int(mo["lead_time_days"] or 7))
                moq = max(1, int(mo["moq"] or 1))
                lt_demand = _calc_lead_time_demand(daily_fc, lt_days)
                if eff_stock - lt_demand < safety:
                    raw_need = max(0.0, lt_demand + safety - eff_stock)
                    order_qty = int(math.ceil(raw_need / float(moq)) * moq) if raw_need > 0 else 0
                    if order_qty > 0:
                        risk = max(0.0, (safety - (eff_stock - lt_demand)) / max(1.0, float(safety)))
                        candidate_offers.append({
                            "vendor_id": vid,
                            "vendor_name": mo["vendor_name"],
                            "unit_price_inr": round(price, 2),
                            "lead_time_days": lt_days,
                            "moq": moq,
                            "lead_time_demand": round(lt_demand, 2),
                            "order_qty": order_qty,
                            "offer_cost": round(order_qty * price, 2),
                            "stockout_risk": risk,
                            "is_illustrative": True,
                        })

            if candidate_offers:
                eligible_parts.append({
                    "part_id": pid,
                    "sku": r["part_number"],
                    "part_name": r["part_name"],
                    "category": r["category"],
                    "criticality": r["criticality"],
                    "target_service_level_pct": float(r["target_service_level_pct"] or 95.0),
                    "current_stock": curr_stock,
                    "stock_in_transit": in_transit,
                    "reorder_point": rop,
                    "safety_stock": safety,
                    "max_stock": int(r["maximum_stock"] or 50),
                    "candidate_offers": candidate_offers,
                })
                first_off = candidate_offers[0]
                input_items.append(
                    PuLPOptimizationInputItem(
                        part_id=pid,
                        part_number=r["part_number"],
                        sku=r["part_number"],
                        part_name=r["part_name"],
                        name=r["part_name"],
                        category=r["category"],
                        criticality=r["criticality"],
                        current_inventory=curr_stock,
                        reorder_point=rop,
                        safety_stock=safety,
                        max_stock=int(r["maximum_stock"] or 50),
                        forecast_demand=first_off["lead_time_demand"],
                        vendor_id=first_off["vendor_id"],
                        supplier_id=first_off["vendor_id"],
                        vendor_name=first_off["vendor_name"],
                        supplier_unit_cost=first_off["unit_price_inr"],
                        lead_time_days=first_off["lead_time_days"],
                        minimum_order_quantity=first_off["moq"],
                        offer_eligible=True,
                        offer_source="illustrative_mfr" if first_off["is_illustrative"] else "po_contract",
                    )
                )

        return {
            "total_catalog_parts": len(part_rows),
            "eligible_parts": eligible_parts,
            "input_items": input_items,
        }

    @staticmethod
    def get_pulp_optimization_input(sourcing_mode: SourcingMode = "include_demo") -> PuLPOptimizationInputResponse:
        bundle = ProcurementService._load_neon_optimization_bundle()
        return PuLPOptimizationInputResponse(
            depot=DEPOT_NAME,
            generated_at=datetime.now(timezone.utc),
            sourcing_mode=sourcing_mode,
            verified_offers_count=len(bundle["input_items"]),
            synthetic_offers_count=0,
            excluded_suppliers_count=0,
            excluded_suppliers=[],
            warnings=[],
            items=bundle["input_items"],
        )

    @staticmethod
    def optimize_procurement(
        request: Optional[ProcurementOptimizationRequest] = None,
        sourcing_mode: Optional[SourcingMode] = None,
    ) -> Dict[str, Any]:
        """
        Executes PuLP + HiGHS MILP optimization over eligible Neon parts without
        vendor/synthetic filtering.
        """
        budget = float(request.total_budget) if (request and request.total_budget is not None) else None
        parts_filter = request.parts_filter if (request and request.parts_filter) else None

        bundle = ProcurementService._load_neon_optimization_bundle(parts_filter=parts_filter)
        opt_result = run_procurement_optimization(
            bundle["eligible_parts"],
            total_budget=budget,
            total_catalog_parts=bundle["total_catalog_parts"],
        )

        # Persist recommendations in DB when optimal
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
                                    rec["recommended_quantity"],
                                    rec["unit_price"],
                                    rec["total_cost"],
                                    rec["priority"],
                                    rec["reason"],
                                    "PuLP-MILP-HiGHS",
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
