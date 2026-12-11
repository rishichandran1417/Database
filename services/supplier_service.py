"""
Supplier Service handling supplier classification (synthetic vs OEM vs verified),
historical PO performance attribution, and sourcing-mode eligibility.
"""

from typing import Any, Dict, Optional, Tuple
from database.connection import get_table_columns


def classify_vendor(vendor_code: Optional[str], vendor_name: Optional[str]) -> Tuple[str, bool, str]:
    """
    Classifies a vendor record without fabricating commercial attributes.
    Returns (supplier_type, is_synthetic, verification_status).
    """
    code = (vendor_code or "").strip().upper()
    name = (vendor_name or "").strip()

    if code.startswith("VND") or name.startswith("KSRTC Synthetic Supplier"):
        return ("synthetic", True, "synthetic_demo")
    if code.startswith("OEM-"):
        return ("oem", False, "registered_unverified_offers")
    return ("registered", False, "verified")


def fetch_vendor_po_stats(conn) -> Dict[str, Dict[str, Any]]:
    """Fetches per-vendor historical PO counts and on-time delivery counts in one query."""
    po_cols = get_table_columns(conn, "purchase_orders")
    exp_col = "promised_delivery_date" if "promised_delivery_date" in po_cols else "expected_delivery_date"
    act_col = "actual_delivery_receipt_date" if "actual_delivery_receipt_date" in po_cols else "actual_delivery_date"
    rows = conn.execute(
        f"""
        SELECT
            CAST(vendor_id AS TEXT) AS vendor_id_key,
            COUNT(*) AS po_count,
            COUNT(CASE WHEN NULLIF({act_col}::text, '') IS NOT NULL
                        AND NULLIF({exp_col}::text, '') IS NOT NULL THEN 1 END) AS deliv_total,
            COUNT(CASE WHEN NULLIF({act_col}::text, '') IS NOT NULL
                        AND NULLIF({exp_col}::text, '') IS NOT NULL
                        AND NULLIF({act_col}::text, '')::timestamptz <= NULLIF({exp_col}::text, '')::timestamptz THEN 1 END) AS deliv_on_time
        FROM purchase_orders
        WHERE vendor_id IS NOT NULL
        GROUP BY CAST(vendor_id AS TEXT)
        """
    ).fetchall()
    return {str(r["vendor_id_key"]): dict(r) for r in rows}


def enrich_vendor_dict(r: dict, po_stats_map: Optional[Dict[str, Dict[str, Any]]] = None) -> dict:
    """Builds a VendorResponse-compatible dict with strict performance-integrity rules."""
    item = dict(r)
    vid = item["vendor_id"]
    vcode = item.get("vendor_code") or str(vid)
    vname = item.get("vendor_name")
    email = item.get("contact_email")
    phone = item.get("contact_phone")
    cat = item.get("vendor_category")
    stat = item.get("active_status") or item.get("contract_supplier_status") or "Active"
    since = item.get("vendor_since") or item.get("contract_start_date")

    supplier_type, is_synthetic, verification_status = classify_vendor(vcode, vname)
    stats = (po_stats_map or {}).get(str(vid), {})
    po_count = int(stats.get("po_count", 0))
    deliv_total = int(stats.get("deliv_total", 0))
    deliv_on_time = int(stats.get("deliv_on_time", 0))
    hist_otd = round((deliv_on_time / deliv_total) * 100.0, 2) if deliv_total > 0 else None

    item["id"] = vid
    item["vendor_code"] = vcode
    item["supplier_code"] = vcode
    item["supplier_name"] = vname
    item["name"] = vname
    item["email"] = email
    item["contactEmail"] = email
    item["phone"] = phone
    item["contactPhone"] = phone
    item["category"] = cat
    item["active_status"] = stat
    item["status"] = stat
    item["created_at"] = since
    if item.get("city") is None and item.get("contact_location"):
        item["city"] = item.get("contact_location")
    if item.get("rating") is None and item.get("delivery_performance_rating") is not None:
        item["rating"] = float(item["delivery_performance_rating"])
    if item.get("quality_rating") is None and item.get("quality_rejection_rate_pct") is not None:
        item["quality_rating"] = round(max(0.0, 5.0 * (1.0 - float(item["quality_rejection_rate_pct"]) / 100.0)), 2)

    item["supplier_type"] = supplier_type
    item["is_synthetic"] = is_synthetic
    item["verification_status"] = verification_status
    item["historical_po_count"] = po_count
    item["historical_on_time_delivery_rate"] = hist_otd
    item["has_verified_offers"] = (not is_synthetic) and po_count > 0

    if supplier_type == "oem" and po_count == 0:
        # Do not expose table-default synthetic ratings/lead times for OEMs with 0 POs/offers
        item["default_lead_time_days"] = None
        item["lead_time_days"] = None
        item["avgLeadTimeDays"] = None
        item["rating"] = None
        item["on_time_delivery_rate"] = None
        item["quality_rating"] = None
        item["performance_status"] = "unavailable"
        item["quality_inspection_status"] = "unavailable"
        item["performance_note"] = (
            "No historical POs, registered supplier-part offers, goods receipts, "
            "or quality inspection records available."
        )
    elif is_synthetic:
        lead_time = item.get("default_lead_time_days") or item.get("standard_lead_time_days")
        item["default_lead_time_days"] = lead_time
        item["lead_time_days"] = lead_time
        item["avgLeadTimeDays"] = lead_time
        item["performance_status"] = "synthetic_historical_po_based" if po_count > 0 else "synthetic_no_po"
        item["quality_inspection_status"] = "unavailable_in_po_table"
        item["performance_note"] = (
            "Synthetic simulation supplier; delivery metrics reflect historical POs, "
            "while GRN quality inspection records are not stored in purchase_orders."
        )
    else:
        lead_time = item.get("default_lead_time_days")
        item["lead_time_days"] = lead_time
        item["avgLeadTimeDays"] = lead_time
        if po_count > 0:
            item["performance_status"] = "verified_po_based"
            item["quality_inspection_status"] = "unavailable_in_po_table"
            item["performance_note"] = None
        else:
            item["rating"] = None
            item["on_time_delivery_rate"] = None
            item["quality_rating"] = None
            item["performance_status"] = "unavailable"
            item["quality_inspection_status"] = "unavailable"
            item["performance_note"] = "No historical POs or goods receipt records available."

    return item
