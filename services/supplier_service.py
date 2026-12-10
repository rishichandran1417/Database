"""
Supplier Service handling supplier classification (synthetic vs OEM vs verified),
historical PO performance attribution, and sourcing-mode eligibility.
"""

from typing import Any, Dict, Optional, Tuple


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


def fetch_vendor_po_stats(conn) -> Dict[int, Dict[str, Any]]:
    """Fetches per-vendor historical PO counts and on-time delivery counts in one query."""
    rows = conn.execute(
        """
        SELECT
            vendor_id,
            COUNT(*) AS po_count,
            COUNT(CASE WHEN actual_delivery_date IS NOT NULL AND expected_delivery_date IS NOT NULL THEN 1 END) AS deliv_total,
            COUNT(CASE WHEN actual_delivery_date IS NOT NULL AND expected_delivery_date IS NOT NULL
                        AND actual_delivery_date <= expected_delivery_date THEN 1 END) AS deliv_on_time
        FROM purchase_orders
        WHERE vendor_id IS NOT NULL
        GROUP BY vendor_id
        """
    ).fetchall()
    return {int(r["vendor_id"]): dict(r) for r in rows}


def enrich_vendor_dict(r: dict, po_stats_map: Optional[Dict[int, Dict[str, Any]]] = None) -> dict:
    """Builds a VendorResponse-compatible dict with strict performance-integrity rules."""
    item = dict(r)
    vid = item["vendor_id"]
    vcode = item.get("vendor_code")
    vname = item.get("vendor_name")
    email = item.get("contact_email")
    phone = item.get("contact_phone")
    cat = item.get("vendor_category")
    stat = item.get("active_status", "Active")
    since = item.get("vendor_since")

    supplier_type, is_synthetic, verification_status = classify_vendor(vcode, vname)
    stats = (po_stats_map or {}).get(int(vid), {})
    po_count = int(stats.get("po_count", 0))
    deliv_total = int(stats.get("deliv_total", 0))
    deliv_on_time = int(stats.get("deliv_on_time", 0))
    hist_otd = round((deliv_on_time / deliv_total) * 100.0, 2) if deliv_total > 0 else None

    item["id"] = vid
    item["supplier_code"] = vcode
    item["supplier_name"] = vname
    item["name"] = vname
    item["email"] = email
    item["contactEmail"] = email
    item["phone"] = phone
    item["contactPhone"] = phone
    item["category"] = cat
    item["status"] = stat
    item["created_at"] = since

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
