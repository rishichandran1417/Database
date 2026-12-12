"""
PuLP + HiGHS Linear Programming Procurement Optimizer.
Solves a binary vendor-selection MILP over eligible under-safety-stock parts
using real Neon lead-time demand, safety stock, MOQ, and candidate vendor offers.
"""

import math
import logging
from datetime import datetime, timezone
from typing import Dict, List, Any, Optional, Tuple
import pulp

logger = logging.getLogger("ksrtc_backend.ml.procurement.optimize")

MIN_BUDGET_INR = 100000.0


def _solve_with_highs(problem: pulp.LpProblem) -> str:
    """Solves PuLP problem using HiGHS solver explicitly."""
    solver = None
    if hasattr(pulp, "HiGHS"):
        try:
            solver = pulp.HiGHS(msg=False)
        except Exception:
            solver = None
    if solver is None:
        solver = pulp.getSolver("HiGHS", msg=False)

    ret = problem.solve(solver)
    raw_status = getattr(ret, "status", None)
    if raw_status is None:
        raw_status = getattr(problem, "status", ret)
    optimal_code = getattr(pulp, "LpStatusOptimal", 1)
    if raw_status in (optimal_code, 1) or getattr(ret, "is_optimal", lambda: False)():
        return "Optimal"
    return str(pulp.LpStatus.get(raw_status, raw_status))


def run_procurement_optimization(
    eligible_parts: List[Dict[str, Any]],
    total_budget: Optional[float] = None,
    total_catalog_parts: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Executes PuLP + HiGHS MILP optimization across eligible parts (each with candidate_offers).
    - Minimum budget: ₹1,00,000 (returns clear message if below).
    - Keeps mandatory-order constraint for eligible parts when budget >= full coverage cost.
    - When budget < full coverage cost, ranks by target service level and stockout risk
      within budget without becoming infeasible.
    - Never orders extra stock beyond MOQ-rounded target quantity, and never exceeds budget.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    catalog_count = total_catalog_parts if total_catalog_parts is not None else len(eligible_parts)
    eligible_count = len(eligible_parts)

    # Minimum cost to cover every eligible part (cheapest valid offer per part)
    budget_required_full = round(
        sum(
            min(float(o["offer_cost"]) for o in p["candidate_offers"])
            for p in eligible_parts
            if p.get("candidate_offers")
        ),
        2,
    )

    if total_budget is not None and total_budget < MIN_BUDGET_INR:
        return {
            "status": "below_minimum_budget",
            "message": "Minimum budget is ₹1,00,000",
            "optimization_engine": "PuLP MILP (HiGHS)",
            "solver_status": "Below-Minimum-Budget",
            "generated_at": now_iso,
            "total_parts_analyzed": catalog_count,
            "eligible_parts_count": eligible_count,
            "excluded_parts_count": max(0, catalog_count - eligible_count),
            "funded_parts_count": 0,
            "unfunded_parts_count": eligible_count,
            "total_parts_to_order": 0,
            "total_recommended_spend": 0.0,
            "budget_cap": float(total_budget),
            "remaining_budget": float(total_budget),
            "budget_utilization_pct": 0.0,
            "budget_required_for_full_coverage": budget_required_full,
            "warnings": ["Minimum budget is ₹1,00,000"],
            "unfunded_parts": [
                {
                    "part_id": p["part_id"],
                    "part_name": p["part_name"],
                    "min_offer_cost": min(float(o["offer_cost"]) for o in p["candidate_offers"]),
                }
                for p in eligible_parts
            ],
            "recommendations": [],
        }

    if not eligible_parts:
        return {
            "status": "optimal",
            "optimization_engine": "PuLP MILP (HiGHS)",
            "solver_status": "Optimal",
            "generated_at": now_iso,
            "total_parts_analyzed": catalog_count,
            "eligible_parts_count": 0,
            "excluded_parts_count": catalog_count,
            "funded_parts_count": 0,
            "unfunded_parts_count": 0,
            "total_parts_to_order": 0,
            "total_recommended_spend": 0.0,
            "budget_cap": float(total_budget) if total_budget is not None else None,
            "remaining_budget": float(total_budget) if total_budget is not None else 0.0,
            "budget_utilization_pct": 0.0,
            "budget_required_for_full_coverage": 0.0,
            "warnings": [],
            "unfunded_parts": [],
            "recommendations": [],
        }

    prob = pulp.LpProblem("KSRTC_Procurement_Optimization", pulp.LpMaximize)

    # Binary selection variable x[(part_idx, offer_idx)]
    x_vars: Dict[Tuple[int, int], pulp.LpVariable] = {}
    for pi, part in enumerate(eligible_parts):
        for oi, _ in enumerate(part["candidate_offers"]):
            name = f"x_p{part['part_id']}_o{oi}"
            if hasattr(prob, "add_variable"):
                x_vars[(pi, oi)] = prob.add_variable(name, lowBound=0, upBound=1, cat=pulp.LpBinary)
            else:
                x_vars[(pi, oi)] = pulp.LpVariable(name, lowBound=0, upBound=1, cat=pulp.LpBinary)

    full_coverage_feasible = total_budget is None or float(total_budget) >= budget_required_full - 1e-6

    # Constraints per eligible part
    for pi, part in enumerate(eligible_parts):
        part_vars = [x_vars[(pi, oi)] for oi in range(len(part["candidate_offers"]))]
        if full_coverage_feasible:
            # Mandatory-order constraint for eligible parts when budget can cover all of them
            prob += pulp.lpSum(part_vars) == 1, f"Mandatory_Order_Part_{part['part_id']}"
        else:
            # Budget-constrained subset: at most 1 vendor per part (never order extra stock)
            prob += pulp.lpSum(part_vars) <= 1, f"Max_One_Offer_Part_{part['part_id']}"

    # Budget constraint
    budget_terms = [
        float(off["offer_cost"]) * x_vars[(pi, oi)]
        for pi, part in enumerate(eligible_parts)
        for oi, off in enumerate(part["candidate_offers"])
    ]
    if total_budget is not None:
        prob += pulp.lpSum(budget_terms) <= float(total_budget), "Total_Budget_Cap_Constraint"

    # Objective:
    # - When full coverage is feasible, minimize total procurement cost across candidate offers.
    # - When budget-constrained, maximize part-level service-level & max-stockout-risk priority
    #   while preferring lower-cost offers per part.
    crit_weights = {"Critical": 3.0, "High": 2.2, "Essential": 1.6, "Medium": 1.3, "Standard": 1.0, "Low": 0.8}
    obj_terms = []
    for pi, part in enumerate(eligible_parts):
        svc_pct = float(part.get("target_service_level_pct") or 95.0)
        crit_w = crit_weights.get(str(part.get("criticality") or "Standard"), 1.0)
        part_max_risk = max(float(o.get("stockout_risk", 0.0)) for o in part["candidate_offers"])
        part_priority = (svc_pct / 100.0) * (1.0 + part_max_risk) * crit_w * 100000.0
        for oi, off in enumerate(part["candidate_offers"]):
            cost_val = float(off["offer_cost"])
            if full_coverage_feasible:
                obj_terms.append((-cost_val) * x_vars[(pi, oi)])
            else:
                obj_terms.append((part_priority - 0.01 * cost_val) * x_vars[(pi, oi)])

    prob += pulp.lpSum(obj_terms), "Maximize_Priority_Coverage"

    solver_status = _solve_with_highs(prob)

    recommendations: List[Dict[str, Any]] = []
    unfunded_parts: List[Dict[str, Any]] = []
    total_spend = 0.0

    for pi, part in enumerate(eligible_parts):
        chosen_oi = None
        for oi in range(len(part["candidate_offers"])):
            var = x_vars[(pi, oi)]
            val = var.value() if hasattr(var, "value") else var.varValue
            if val is not None and round(float(val)) == 1:
                chosen_oi = oi
                break

        if chosen_oi is None:
            min_off = min(part["candidate_offers"], key=lambda o: float(o["offer_cost"]))
            unfunded_parts.append({
                "part_id": part["part_id"],
                "part_number": part.get("sku"),
                "part_name": part["part_name"],
                "criticality": part.get("criticality"),
                "target_service_level_pct": part.get("target_service_level_pct"),
                "safety_stock": part.get("safety_stock"),
                "current_stock": part.get("current_stock"),
                "stock_in_transit": part.get("stock_in_transit"),
                "min_offer_cost": round(float(min_off["offer_cost"]), 2),
                "reason": "Excluded due to budget constraint (lower priority than funded parts)",
            })
            continue

        off = part["candidate_offers"][chosen_oi]
        qty = int(off["order_qty"])
        unit_price = float(off["unit_price_inr"])
        line_cost = round(qty * unit_price, 2)
        total_spend += line_cost

        curr_stock = int(part.get("current_stock", 0))
        in_transit = int(part.get("stock_in_transit", 0))
        safety = int(part.get("safety_stock", 0))
        lt_demand = float(off.get("lead_time_demand", 0.0))
        risk = float(off.get("stockout_risk", 0.0))
        svc_pct = float(part.get("target_service_level_pct") or 95.0)
        priority = "High" if risk >= 0.5 or svc_pct >= 98.0 else "Medium"

        terms_suffix = " (illustrative terms)" if off.get("is_illustrative") else ""
        sup_display = f"{off['vendor_name']}{terms_suffix}"

        recommendations.append({
            "part_id": part["part_id"],
            "part_number": part.get("sku"),
            "sku": part.get("sku"),
            "part": part["part_name"],
            "part_name": part["part_name"],
            "category": part.get("category", "General"),
            "criticality": part.get("criticality", "Standard"),
            "target_service_level_pct": svc_pct,
            "current_stock": curr_stock,
            "current_inventory": curr_stock,
            "stock_before_purchase": curr_stock,
            "stock_in_transit": in_transit,
            "incoming_po_qty": in_transit,
            "effective_stock": curr_stock + in_transit,
            "safety_stock": safety,
            "reorder_point": int(part.get("reorder_point", 0)),
            "lead_time_demand": round(lt_demand, 2),
            "forecast_demand": round(lt_demand, 2),
            "recommended_quantity": qty,
            "quantity": qty,
            "post_order_stock": curr_stock + in_transit + qty,
            "projected_stock_after_purchase": curr_stock + in_transit + qty,
            "unit_price": round(unit_price, 2),
            "supplier_unit_price": round(unit_price, 2),
            "total_cost": line_cost,
            "line_total": line_cost,
            "vendor_id": off["vendor_id"],
            "supplier_id": off["vendor_id"],
            "supplier": sup_display,
            "supplier_name": sup_display,
            "is_illustrative_terms": bool(off.get("is_illustrative")),
            "lead_time_days": int(off["lead_time_days"]),
            "supplier_lead_time_days": int(off["lead_time_days"]),
            "moq": int(off["moq"]),
            "minimum_order_quantity": int(off["moq"]),
            "stockout_risk": round(risk, 4),
            "priority": priority,
            "procurement_priority": priority,
            "reason": (
                f"Stock+InTransit ({curr_stock}+{in_transit}) - LT Demand ({lt_demand:.1f} over {off['lead_time_days']}d) "
                f"< Safety Stock ({safety}). Order {qty} units (MOQ {off['moq']}) from {sup_display} at ₹{unit_price:,.2f}/unit "
                f"(Service Level Target: {svc_pct:.0f}%)."
            ),
            "recommendation_reason": (
                f"Stock+InTransit ({curr_stock}+{in_transit}) - LT Demand ({lt_demand:.1f} over {off['lead_time_days']}d) "
                f"< Safety Stock ({safety}). Order {qty} units (MOQ {off['moq']}) from {sup_display} at ₹{unit_price:,.2f}/unit."
            ),
        })

    recommendations.sort(key=lambda r: (-float(r["stockout_risk"]), -float(r["target_service_level_pct"]), -float(r["total_cost"])))
    total_spend = round(total_spend, 2)
    remaining_budget = round(max(0.0, float(total_budget) - total_spend), 2) if total_budget is not None else 0.0
    util_pct = round((total_spend / float(total_budget)) * 100.0, 2) if total_budget and float(total_budget) > 0 else 0.0

    warnings: List[str] = []
    if total_budget is not None and float(total_budget) < budget_required_full:
        warnings.append(
            f"Budget ₹{float(total_budget):,.2f} covers {len(recommendations)} of {eligible_count} eligible parts; "
            f"budget required for full coverage is ₹{budget_required_full:,.2f}."
        )
    elif total_budget is not None and float(total_budget) >= budget_required_full:
        warnings.append(
            f"All {eligible_count} eligible parts are fully covered; ₹{remaining_budget:,.2f} remains unallocated (no extra stock ordered)."
        )

    return {
        "status": "optimal" if solver_status == "Optimal" else solver_status.lower(),
        "optimization_engine": "PuLP MILP (HiGHS)",
        "solver_status": solver_status,
        "generated_at": now_iso,
        "total_parts_analyzed": catalog_count,
        "eligible_parts_count": eligible_count,
        "excluded_parts_count": max(0, catalog_count - eligible_count),
        "funded_parts_count": len(recommendations),
        "unfunded_parts_count": len(unfunded_parts),
        "total_parts_to_order": len(recommendations),
        "total_recommended_spend": total_spend,
        "budget_cap": float(total_budget) if total_budget is not None else None,
        "remaining_budget": remaining_budget,
        "budget_utilization_pct": util_pct,
        "budget_required_for_full_coverage": budget_required_full,
        "warnings": warnings,
        "unfunded_parts": unfunded_parts,
        "recommendations": recommendations,
    }
