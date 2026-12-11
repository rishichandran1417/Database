"""
Purchase Order Service handling multi-item PO creation, status transitions, and atomic inventory stock updates.
"""

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from fastapi import HTTPException, status
from psycopg import errors

from database.connection import get_db_connection, get_table_columns
from schemas.purchase_order import (
    PaginatedPurchaseOrderResponse,
    PurchaseOrderCreate,
    PurchaseOrderItemCreate,
    PurchaseOrderItemResponse,
    PurchaseOrderResponse,
    PurchaseOrderStatusBreakdown,
    PurchaseOrderStatusUpdate,
    PurchaseOrderSummaryResponse,
    PurchaseOrderUpdate,
)

logger = logging.getLogger("ksrtc_backend.services.purchase_order")
DEPOT_NAME = "KSRTC Central Stores"


def _format_date_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    if hasattr(val, "strftime"):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    return s[:10] if s else None


def build_po_response(po_row: dict, items: list) -> PurchaseOrderResponse:
    item_responses = []
    total_calc = 0.0
    for it in items:
        qty = it.get("ordered_quantity") if it.get("ordered_quantity") is not None else it.get("quantity", 0)
        uprice = float(it.get("unit_price") if it.get("unit_price") is not None else it.get("unit_cost", 0.0))
        disc = float(it.get("discount_percentage") or 0.0)
        tax = float(it.get("tax_percentage") or 0.0)
        ltot = float(it.get("line_total") or (qty * uprice * (1.0 - disc / 100.0) * (1.0 + tax / 100.0)))
        total_calc += ltot

        poid = it.get("po_id") or it.get("purchase_order_id")
        poi_id = it.get("po_item_id") or it.get("id")
        rec_qty = it.get("received_quantity", 0)
        pend_qty = it.get("pending_quantity", max(0, qty - rec_qty))

        item_responses.append(
            PurchaseOrderItemResponse(
                po_item_id=poi_id,
                id=poi_id,
                po_id=poid,
                purchase_order_id=poid,
                part_id=it["part_id"],
                part_name=it.get("part_name"),
                part=it.get("part_name"),
                part_number=it.get("part_number") or it.get("sku"),
                sku=it.get("part_number") or it.get("sku"),
                ordered_quantity=qty,
                quantity=qty,
                unit_price=uprice,
                unit_cost=uprice,
                unitPrice=uprice,
                discount_percentage=disc,
                tax_percentage=tax,
                line_total=ltot,
                total_cost=ltot,
                received_quantity=rec_qty,
                receivedQuantity=rec_qty,
                pending_quantity=pend_qty,
                item_status=it.get("item_status", "Pending"),
            )
        )

    tot_val = float(po_row.get("total_order_value") or po_row.get("total_value") or total_calc)
    order_dt = po_row.get("po_date") or po_row.get("order_date")
    exp_dt = po_row.get("expected_delivery_date") or po_row.get("expected_date")
    act_dt = po_row.get("actual_delivery_date") or po_row.get("received_date")

    poid = po_row.get("po_id") or po_row.get("id")
    v_id = po_row.get("vendor_id") or po_row.get("supplier_id")
    v_name = po_row.get("vendor_name") or po_row.get("supplier_name") or "Primary Vendor"

    return PurchaseOrderResponse(
        po_id=poid,
        id=poid,
        po_number=po_row["po_number"],
        poNumber=po_row["po_number"],
        vendor_id=v_id,
        supplier_id=v_id,
        vendor_name=v_name,
        supplier_name=v_name,
        supplier=v_name,
        depot=DEPOT_NAME,
        status=po_row.get("status", "Draft"),
        po_date=order_dt,
        order_date=order_dt,
        poDate=_format_date_str(order_dt),
        expected_delivery_date=exp_dt,
        expected_date=exp_dt,
        expectedDelivery=_format_date_str(exp_dt),
        actual_delivery_date=act_dt,
        received_date=act_dt,
        payment_terms=po_row.get("payment_terms"),
        currency=po_row.get("currency") or "INR",
        total_order_value=tot_val,
        total_value=tot_val,
        total=tot_val,
        created_by=po_row.get("created_by") or "Procurement Officer",
        created_at=order_dt,
        items=item_responses,
        lines=item_responses,
    )


PO_SORT_COLUMNS: Dict[str, str] = {
    "po_id": "po.po_id",
    "po_number": "po.po_number",
    "po_date": "po.po_date",
    "order_date": "po.po_date",
    "expected_delivery_date": "po.expected_delivery_date",
    "expected_date": "po.expected_delivery_date",
    "actual_delivery_date": "po.actual_delivery_date",
    "status": "po.status",
    "total_order_value": "po.total_order_value",
    "total_value": "po.total_order_value",
    "vendor_name": "COALESCE(v.vendor_name, '')",
    "supplier_name": "COALESCE(v.vendor_name, '')",
}

FLAT_PO_SORT_COLUMNS: Dict[str, str] = {
    "po_id": "po.po_date",
    "po_number": "po.po_number",
    "po_date": "po.po_date",
    "order_date": "po.po_date",
    "expected_delivery_date": "po.promised_delivery_date",
    "expected_date": "po.promised_delivery_date",
    "promised_delivery_date": "po.promised_delivery_date",
    "actual_delivery_date": "po.actual_delivery_receipt_date",
    "actual_delivery_receipt_date": "po.actual_delivery_receipt_date",
    "status": "po.po_status",
    "po_status": "po.po_status",
    "total_order_value": "po.total_po_value_inr",
    "total_value": "po.total_po_value_inr",
    "total_po_value_inr": "po.total_po_value_inr",
    "vendor_name": "COALESCE(v.vendor_name, po.vendor_name, '')",
    "supplier_name": "COALESCE(v.vendor_name, po.vendor_name, '')",
}


def _build_flat_po_item(row: dict) -> dict:
    qty = int(row.get("ordered_quantity") or 0)
    uprice = float(row.get("unit_price_inr") or 0.0)
    ltot = float(row.get("total_po_value_inr") or (qty * uprice))
    rec_qty = int(row.get("received_quantity") or 0)
    pend_qty = int(row.get("pending_quantity") if row.get("pending_quantity") is not None else max(0, qty - rec_qty))
    po_num = row["po_number"]
    return {
        "po_item_id": f"{po_num}-1",
        "id": f"{po_num}-1",
        "po_id": po_num,
        "purchase_order_id": po_num,
        "part_id": row.get("part_id") or 0,
        "part_name": row.get("part_name"),
        "part_number": str(row.get("part_id") or ""),
        "sku": str(row.get("part_id") or ""),
        "ordered_quantity": qty,
        "unit_price": uprice,
        "line_total": ltot,
        "received_quantity": rec_qty,
        "pending_quantity": pend_qty,
        "item_status": row.get("po_status") or "Open",
    }


def _build_po_filters(
    status_filter: Optional[str],
    search: Optional[str],
    vendor_id: Optional[Union[int, str]],
    overdue_only: bool,
    has_po_id: bool = True,
    has_vendor_code: bool = True,
) -> Tuple[str, List[Any]]:
    clauses: List[str] = ["1=1"]
    params: List[Any] = []
    status_col = "po.status" if has_po_id else "po.po_status"
    exp_col = "po.expected_delivery_date" if has_po_id else "po.promised_delivery_date"

    if status_filter and status_filter.strip():
        st = status_filter.strip().lower()
        if st == "overdue":
            overdue_only = True
        else:
            clauses.append(f"LOWER({status_col}) = LOWER(%s)")
            params.append(status_filter.strip())

    if overdue_only:
        clauses.append(
            f"LOWER({status_col}) NOT IN ('received', 'delivered', 'completed', 'cancelled') "
            f"AND NULLIF({exp_col}::text, '') IS NOT NULL "
            f"AND NULLIF({exp_col}::text, '')::timestamptz < NOW()"
        )

    if vendor_id is not None:
        clauses.append("CAST(po.vendor_id AS TEXT) = CAST(%s AS TEXT)")
        params.append(str(vendor_id))

    if search and search.strip():
        pattern = f"%{search.strip()}%"
        if has_po_id:
            vcode_expr = "COALESCE(v.vendor_code, '')" if has_vendor_code else "CAST(po.vendor_id AS TEXT)"
            clauses.append(
                f"(po.po_number ILIKE %s OR COALESCE(v.vendor_name, '') ILIKE %s OR {vcode_expr} ILIKE %s)"
            )
            params.extend([pattern, pattern, pattern])
        else:
            clauses.append(
                "(po.po_number ILIKE %s OR COALESCE(v.vendor_name, po.vendor_name, '') ILIKE %s "
                "OR CAST(po.vendor_id AS TEXT) ILIKE %s OR COALESCE(po.part_name, '') ILIKE %s)"
            )
            params.extend([pattern, pattern, pattern, pattern])

    return " AND ".join(clauses), params


class PurchaseOrderService:
    @staticmethod
    def get_purchase_orders(
        limit: int = 25,
        offset: int = 0,
        status: Optional[str] = None,
        search: Optional[str] = None,
        vendor_id: Optional[Union[int, str]] = None,
        overdue_only: bool = False,
        sort_by: str = "po_id",
        sort_order: str = "desc",
        include_items: bool = True,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        req_id = request_id or uuid.uuid4().hex[:12]
        t_start = time.perf_counter()

        t_before_conn = time.perf_counter()
        with get_db_connection() as conn:
            t_after_conn = time.perf_counter()
            conn_acquire_ms = (t_after_conn - t_before_conn) * 1000.0

            po_cols = get_table_columns(conn, "purchase_orders")
            v_cols = get_table_columns(conn, "vendors")
            has_po_id = "po_id" in po_cols
            has_vendor_code = "vendor_code" in v_cols

            where_sql, params = _build_po_filters(
                status, search, vendor_id, overdue_only, has_po_id=has_po_id, has_vendor_code=has_vendor_code
            )
            direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"

            if has_po_id:
                sort_col = PO_SORT_COLUMNS.get(sort_by, "po.po_id")
                order_clause = f"{sort_col} {direction}" if sort_col == "po.po_id" else f"{sort_col} {direction}, po.po_id DESC"
                query = f"""
                    SELECT 
                        po.po_id, po.po_id AS id, po.po_number, po.vendor_id, po.vendor_id AS supplier_id,
                        po.po_date, po.po_date AS order_date, po.expected_delivery_date, po.expected_delivery_date AS expected_date,
                        po.actual_delivery_date, po.actual_delivery_date AS received_date, po.status, po.payment_terms,
                        po.currency, po.total_order_value, po.total_order_value AS total_value, po.created_by,
                        v.vendor_name, v.vendor_name AS supplier_name,
                        COUNT(*) OVER() AS _total_count
                    FROM purchase_orders po
                    LEFT JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(po.vendor_id AS TEXT)
                    WHERE {where_sql}
                    ORDER BY {order_clause}
                    LIMIT %s OFFSET %s
                """
            else:
                sort_col = FLAT_PO_SORT_COLUMNS.get(sort_by, "po.po_date")
                order_clause = f"{sort_col} {direction}, po.po_number {direction}"
                query = f"""
                    SELECT 
                        po.po_number AS po_id, po.po_number AS id, po.po_number,
                        po.vendor_id, po.vendor_id AS supplier_id,
                        COALESCE(v.vendor_name, po.vendor_name) AS vendor_name,
                        COALESCE(v.vendor_name, po.vendor_name) AS supplier_name,
                        po.po_date, po.po_date AS order_date,
                        po.promised_delivery_date AS expected_delivery_date,
                        po.promised_delivery_date AS expected_date,
                        po.actual_delivery_receipt_date AS actual_delivery_date,
                        po.actual_delivery_receipt_date AS received_date,
                        po.po_status AS status,
                        'INR' AS currency,
                        po.total_po_value_inr AS total_order_value,
                        po.total_po_value_inr AS total_value,
                        po.part_id, po.part_name, po.ordered_quantity, po.unit_price_inr,
                        po.received_quantity, po.pending_quantity,
                        COUNT(*) OVER() AS _total_count
                    FROM purchase_orders po
                    LEFT JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(po.vendor_id AS TEXT)
                    WHERE {where_sql}
                    ORDER BY {order_clause}
                    LIMIT %s OFFSET %s
                """
            query_params = [*params, limit, offset]

            t_before_sql = time.perf_counter()
            orders = conn.execute(query, query_params).fetchall()
            if orders:
                total = int(orders[0]["_total_count"])
            elif offset > 0:
                count_row = conn.execute(
                    f"""SELECT COUNT(*) AS total
                        FROM purchase_orders po
                        LEFT JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(po.vendor_id AS TEXT)
                        WHERE {where_sql}""",
                    params,
                ).fetchone()
                total = int(count_row["total"]) if count_row else 0
            else:
                total = 0

            items_map: Dict[Any, list] = {o["po_id"]: [] for o in orders}
            if orders and include_items:
                if has_po_id:
                    po_ids = [o["po_id"] for o in orders]
                    items_query = """
                        SELECT 
                            poi.po_item_id, poi.po_item_id AS id, poi.po_id, poi.po_id AS purchase_order_id,
                            poi.part_id, poi.ordered_quantity, poi.ordered_quantity AS quantity, poi.unit_price,
                            poi.unit_price AS unit_cost, poi.discount_percentage, poi.tax_percentage, poi.line_total,
                            poi.line_total AS total_cost, poi.received_quantity, poi.pending_quantity, poi.item_status,
                            p.part_name, p.part_name AS name, p.part_number, p.part_number AS sku
                        FROM purchase_order_items poi
                        JOIN parts p ON p.part_id = poi.part_id
                        WHERE poi.po_id = ANY(%s)
                        ORDER BY poi.po_item_id ASC
                    """
                    all_items = conn.execute(items_query, (po_ids,)).fetchall()
                    for it in all_items:
                        items_map[it["po_id"]].append(dict(it))
                else:
                    for o in orders:
                        items_map[o["po_id"]] = [_build_flat_po_item(dict(o))]
            t_after_sql = time.perf_counter()
            sql_exec_ms = (t_after_sql - t_before_sql) * 1000.0

        t_before_ser = time.perf_counter()
        items = []
        for o in orders:
            row_dict = dict(o)
            row_dict.pop("_total_count", None)
            items.append(build_po_response(row_dict, items_map[o["po_id"]]))
        t_after_ser = time.perf_counter()
        serialize_ms = (t_after_ser - t_before_ser) * 1000.0
        total_ms = (t_after_ser - t_start) * 1000.0

        logger.info(
            "purchase_orders.list request_id=%s total=%d returned=%d limit=%d offset=%d include_items=%s "
            "conn_acquire_ms=%.2f sql_exec_ms=%.2f serialize_ms=%.2f total_ms=%.2f",
            req_id,
            total,
            len(items),
            limit,
            offset,
            include_items,
            conn_acquire_ms,
            sql_exec_ms,
            serialize_ms,
            total_ms,
        )

        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }

    @staticmethod
    def get_purchase_order_summary(request_id: Optional[str] = None) -> PurchaseOrderSummaryResponse:
        req_id = request_id or uuid.uuid4().hex[:12]
        t_start = time.perf_counter()

        t_before_conn = time.perf_counter()
        with get_db_connection() as conn:
            t_after_conn = time.perf_counter()
            conn_acquire_ms = (t_after_conn - t_before_conn) * 1000.0

            po_cols = get_table_columns(conn, "purchase_orders")
            status_col = "po_status" if "po_status" in po_cols else "status"
            exp_col = "promised_delivery_date" if "promised_delivery_date" in po_cols else "expected_delivery_date"
            act_col = "actual_delivery_receipt_date" if "actual_delivery_receipt_date" in po_cols else "actual_delivery_date"
            val_col = "total_po_value_inr" if "total_po_value_inr" in po_cols else "total_order_value"

            t_before_sql = time.perf_counter()
            stats = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_orders,
                    COUNT(CASE WHEN LOWER({status_col}) IN ('open', 'draft', 'ordered', 'partially received', 'pending', 'in transit') THEN 1 END) AS open_orders,
                    COUNT(CASE WHEN LOWER({status_col}) = 'draft' THEN 1 END) AS draft_orders,
                    COUNT(CASE WHEN LOWER({status_col}) = 'ordered' THEN 1 END) AS ordered_orders,
                    COUNT(CASE WHEN LOWER({status_col}) = 'partially received' THEN 1 END) AS partially_received_orders,
                    COUNT(CASE WHEN LOWER({status_col}) IN ('received', 'delivered', 'completed') THEN 1 END) AS received_orders,
                    COUNT(CASE WHEN LOWER({status_col}) = 'cancelled' THEN 1 END) AS cancelled_orders,
                    COUNT(CASE WHEN LOWER({status_col}) NOT IN ('received', 'delivered', 'completed', 'cancelled')
                                AND NULLIF({exp_col}::text, '') IS NOT NULL
                                AND NULLIF({exp_col}::text, '')::timestamptz < NOW() THEN 1 END) AS overdue_orders,
                    COUNT(CASE WHEN NULLIF({act_col}::text, '') IS NOT NULL
                                AND NULLIF({exp_col}::text, '') IS NOT NULL
                                AND NULLIF({act_col}::text, '')::timestamptz <= NULLIF({exp_col}::text, '')::timestamptz THEN 1 END) AS on_time_deliveries,
                    COUNT(CASE WHEN NULLIF({act_col}::text, '') IS NOT NULL
                                AND NULLIF({exp_col}::text, '') IS NOT NULL THEN 1 END) AS with_actual_delivery,
                    COALESCE(SUM({val_col}), 0) AS total_expenditure,
                    COALESCE(SUM(CASE WHEN LOWER({status_col}) IN ('open', 'draft', 'ordered', 'partially received', 'pending', 'in transit')
                                      THEN {val_col} ELSE 0 END), 0) AS open_orders_value
                FROM purchase_orders
                """
            ).fetchone()
            breakdown_rows = conn.execute(
                f"""
                SELECT {status_col} AS status, COUNT(*) AS count, COALESCE(SUM({val_col}), 0) AS total_value
                FROM purchase_orders
                GROUP BY {status_col}
                ORDER BY count DESC
                """
            ).fetchall()
            t_after_sql = time.perf_counter()
            sql_exec_ms = (t_after_sql - t_before_sql) * 1000.0

        t_before_ser = time.perf_counter()
        with_deliv = int(stats["with_actual_delivery"]) if stats else 0
        on_time = int(stats["on_time_deliveries"]) if stats else 0
        on_time_rate = round((on_time / with_deliv) * 100.0, 2) if with_deliv > 0 else 0.0

        summary = PurchaseOrderSummaryResponse(
            total_orders=int(stats["total_orders"]) if stats else 0,
            open_orders=int(stats["open_orders"]) if stats else 0,
            draft_orders=int(stats["draft_orders"]) if stats else 0,
            ordered_orders=int(stats["ordered_orders"]) if stats else 0,
            partially_received_orders=int(stats["partially_received_orders"]) if stats else 0,
            received_orders=int(stats["received_orders"]) if stats else 0,
            cancelled_orders=int(stats["cancelled_orders"]) if stats else 0,
            overdue_orders=int(stats["overdue_orders"]) if stats else 0,
            on_time_deliveries=on_time,
            on_time_delivery_rate=on_time_rate,
            total_expenditure=float(stats["total_expenditure"]) if stats else 0.0,
            open_orders_value=float(stats["open_orders_value"]) if stats else 0.0,
            status_breakdown=[
                PurchaseOrderStatusBreakdown(
                    status=r["status"],
                    count=int(r["count"]),
                    total_value=float(r["total_value"]),
                )
                for r in breakdown_rows
            ],
        )
        t_after_ser = time.perf_counter()
        serialize_ms = (t_after_ser - t_before_ser) * 1000.0
        total_ms = (t_after_ser - t_start) * 1000.0

        logger.info(
            "purchase_orders.summary request_id=%s total_orders=%d conn_acquire_ms=%.2f sql_exec_ms=%.2f serialize_ms=%.2f total_ms=%.2f",
            req_id,
            summary.total_orders,
            conn_acquire_ms,
            sql_exec_ms,
            serialize_ms,
            total_ms,
        )
        return summary

    @staticmethod
    def get_purchase_order(id_or_number: str) -> PurchaseOrderResponse:
        with get_db_connection() as conn:
            po_cols = get_table_columns(conn, "purchase_orders")
            has_po_id = "po_id" in po_cols

            if not has_po_id:
                po = conn.execute(
                    """SELECT
                           po.po_number AS po_id, po.po_number AS id, po.po_number,
                           po.vendor_id, po.vendor_id AS supplier_id,
                           COALESCE(v.vendor_name, po.vendor_name) AS vendor_name,
                           COALESCE(v.vendor_name, po.vendor_name) AS supplier_name,
                           po.po_date, po.po_date AS order_date,
                           po.promised_delivery_date AS expected_delivery_date,
                           po.promised_delivery_date AS expected_date,
                           po.actual_delivery_receipt_date AS actual_delivery_date,
                           po.actual_delivery_receipt_date AS received_date,
                           po.po_status AS status,
                           'INR' AS currency,
                           po.total_po_value_inr AS total_order_value,
                           po.total_po_value_inr AS total_value,
                           po.part_id, po.part_name, po.ordered_quantity, po.unit_price_inr,
                           po.received_quantity, po.pending_quantity
                       FROM purchase_orders po
                       LEFT JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(po.vendor_id AS TEXT)
                       WHERE po.po_number = %s
                       LIMIT 1""",
                    (id_or_number,),
                ).fetchone()
                if not po:
                    raise HTTPException(status_code=404, detail="Purchase order not found.")
                po_d = dict(po)
                return build_po_response(po_d, [_build_flat_po_item(po_d)])

            if id_or_number.isdigit():
                po = conn.execute(
                    "SELECT po.*, v.vendor_name FROM purchase_orders po LEFT JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(po.vendor_id AS TEXT) WHERE po.po_id = %s",
                    (int(id_or_number),),
                ).fetchone()
            else:
                po = conn.execute(
                    "SELECT po.*, v.vendor_name FROM purchase_orders po LEFT JOIN vendors v ON CAST(v.vendor_id AS TEXT) = CAST(po.vendor_id AS TEXT) WHERE po.po_number = %s",
                    (id_or_number,),
                ).fetchone()

            if not po:
                raise HTTPException(status_code=404, detail="Purchase order not found.")

            items = conn.execute(
                """SELECT poi.*, p.part_name, p.part_number, p.part_number AS sku
                   FROM purchase_order_items poi
                   JOIN parts p ON p.part_id = poi.part_id
                   WHERE poi.po_id = %s
                   ORDER BY poi.po_item_id ASC""",
                (po["po_id"],),
            ).fetchall()

            return build_po_response(dict(po), [dict(it) for it in items])

    @staticmethod
    def create_purchase_order(payload: PurchaseOrderCreate) -> PurchaseOrderResponse:
        with get_db_connection() as conn:
            with conn.transaction():
                po_cols = get_table_columns(conn, "purchase_orders")
                v_cols = get_table_columns(conn, "vendors")
                has_po_id = "po_id" in po_cols

                vendor_id = payload.vendor_id or payload.supplier_id
                v_name_input = payload.vendor or payload.supplier
                if not vendor_id and v_name_input:
                    if "vendor_code" in v_cols:
                        v_row = conn.execute(
                            "SELECT vendor_id FROM vendors WHERE LOWER(vendor_name) = LOWER(%s) OR LOWER(vendor_code) = LOWER(%s) LIMIT 1",
                            (v_name_input.strip(), v_name_input.strip()),
                        ).fetchone()
                    else:
                        v_row = conn.execute(
                            "SELECT vendor_id FROM vendors WHERE LOWER(vendor_name) = LOWER(%s) OR LOWER(CAST(vendor_id AS TEXT)) = LOWER(%s) LIMIT 1",
                            (v_name_input.strip(), v_name_input.strip()),
                        ).fetchone()
                    if v_row:
                        vendor_id = v_row["vendor_id"]

                po_num = payload.po_number
                if not po_num:
                    year = datetime.now().year
                    if has_po_id:
                        seq_row = conn.execute("SELECT COALESCE(MAX(po_id), 0) + 1 AS count FROM purchase_orders").fetchone()
                    else:
                        seq_row = conn.execute("SELECT COUNT(*) + 1 AS count FROM purchase_orders").fetchone()
                    seq = seq_row["count"] if seq_row else 1
                    po_num = f"PO-{year}-{seq:04d}"

                items_to_create = list(payload.items)
                single_qty = payload.ordered_quantity or payload.quantity
                if not items_to_create and payload.part_id and single_qty:
                    unit_c = payload.unit_price if payload.unit_price is not None else payload.unit_cost
                    if unit_c is None:
                        p_cost = conn.execute("SELECT standard_cost FROM parts WHERE part_id = %s", (payload.part_id,)).fetchone()
                        unit_c = float(p_cost["standard_cost"]) if p_cost else 0.0
                    items_to_create.append(PurchaseOrderItemCreate(part_id=payload.part_id, ordered_quantity=single_qty, unit_price=unit_c))

                if not items_to_create:
                    raise HTTPException(status_code=400, detail="Purchase order must contain at least one line item.")

                total_val = 0.0
                processed_items = []
                for it in items_to_create:
                    qty = it.ordered_quantity or it.quantity or 1
                    u_price = it.unit_price if it.unit_price is not None else (it.unit_cost or 0.0)
                    disc = it.discount_percentage or 0.0
                    tax = it.tax_percentage or 0.0
                    ltot = it.line_total if it.line_total is not None else round(qty * u_price * (1.0 - disc / 100.0) * (1.0 + tax / 100.0), 2)
                    total_val += ltot
                    processed_items.append({
                        "part_id": it.part_id,
                        "ordered_quantity": qty,
                        "unit_price": u_price,
                        "discount_percentage": disc,
                        "tax_percentage": tax,
                        "line_total": ltot,
                    })

                order_dt = payload.po_date or payload.order_date or datetime.now(timezone.utc)
                exp_dt = payload.expected_delivery_date or payload.expected_date

                if not has_po_id:
                    first_item = processed_items[0]
                    part_row = conn.execute("SELECT part_name FROM parts WHERE part_id = %s", (first_item["part_id"],)).fetchone()
                    part_name = part_row["part_name"] if part_row else f"Part {first_item['part_id']}"
                    v_name = v_name_input
                    if vendor_id and not v_name:
                        vr = conn.execute("SELECT vendor_name FROM vendors WHERE CAST(vendor_id AS TEXT) = CAST(%s AS TEXT)", (str(vendor_id),)).fetchone()
                        v_name = vr["vendor_name"] if vr else None
                    po_record = conn.execute(
                        """INSERT INTO purchase_orders
                           (po_number, po_date, vendor_id, vendor_name, part_id, part_name,
                            ordered_quantity, unit_price_inr, total_po_value_inr,
                            promised_delivery_date, received_quantity, rejected_quantity, pending_quantity, po_status)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 0, %s, 'Open')
                           RETURNING *""",
                        (
                            po_num, order_dt, vendor_id, v_name,
                            first_item["part_id"], part_name,
                            first_item["ordered_quantity"], first_item["unit_price"], total_val,
                            exp_dt, first_item["ordered_quantity"],
                        ),
                    ).fetchone()
                    return PurchaseOrderService.get_purchase_order(po_record["po_number"])

                po_record = conn.execute(
                    """INSERT INTO purchase_orders 
                       (po_number, vendor_id, po_date, expected_delivery_date, status, payment_terms, currency, total_order_value, created_by)
                       VALUES (%s, %s, %s, %s, 'Draft', %s, %s, %s, %s)
                       RETURNING *""",
                    (po_num, vendor_id, order_dt, exp_dt, payload.payment_terms or "Net 30", payload.currency or "INR", total_val, payload.created_by or "Procurement Officer"),
                ).fetchone()

                created_items = []
                for it in processed_items:
                    part = conn.execute("SELECT part_id, part_name, part_number FROM parts WHERE part_id = %s", (it["part_id"],)).fetchone()
                    if not part:
                        raise HTTPException(status_code=404, detail=f"Part with id {it['part_id']} not found.")

                    item_row = conn.execute(
                        """INSERT INTO purchase_order_items 
                           (po_id, part_id, ordered_quantity, unit_price, discount_percentage, tax_percentage, line_total, received_quantity, pending_quantity, item_status)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, 0, %s, 'Pending')
                           RETURNING *""",
                        (po_record["po_id"], it["part_id"], it["ordered_quantity"], it["unit_price"], it["discount_percentage"], it["tax_percentage"], it["line_total"], it["ordered_quantity"]),
                    ).fetchone()

                    item_dict = dict(item_row)
                    item_dict["part_name"] = part["part_name"]
                    item_dict["part_number"] = part["part_number"]
                    item_dict["sku"] = part["part_number"]
                    created_items.append(item_dict)

                    conn.execute(
                        """UPDATE inventory 
                           SET stock_in_transit = COALESCE(stock_in_transit, 0) + %s,
                               last_updated = NOW()
                           WHERE part_id = %s""",
                        (it["ordered_quantity"], it["part_id"]),
                    )

                v_name = None
                if vendor_id:
                    v_row = conn.execute("SELECT vendor_name FROM vendors WHERE vendor_id = %s", (vendor_id,)).fetchone()
                    if v_row:
                        v_name = v_row["vendor_name"]

                po_dict = dict(po_record)
                po_dict["vendor_name"] = v_name
                return build_po_response(po_dict, created_items)

    @staticmethod
    def update_purchase_order_status(id_or_number: str, payload: PurchaseOrderStatusUpdate) -> PurchaseOrderResponse:
        target_status = payload.status.capitalize()
        with get_db_connection() as conn:
            with conn.transaction():
                po_cols = get_table_columns(conn, "purchase_orders")
                has_po_id = "po_id" in po_cols

                if not has_po_id:
                    po = conn.execute("SELECT * FROM purchase_orders WHERE po_number = %s FOR UPDATE", (id_or_number,)).fetchone()
                    if not po:
                        raise HTTPException(status_code=404, detail="Purchase order not found.")
                    curr_status = (po.get("po_status") or "").capitalize()
                    if curr_status == target_status:
                        return PurchaseOrderService.get_purchase_order(po["po_number"])
                    if curr_status in ("Received", "Cancelled") and target_status in ("Received", "Draft"):
                        raise HTTPException(status_code=409, detail=f"Cannot change status of an already '{curr_status}' purchase order.")
                    if target_status == "Received":
                        conn.execute(
                            """UPDATE purchase_orders
                               SET po_status = 'Received',
                                   received_quantity = ordered_quantity,
                                   pending_quantity = 0,
                                   actual_delivery_receipt_date = NOW()
                               WHERE po_number = %s""",
                            (po["po_number"],),
                        )
                    else:
                        conn.execute(
                            "UPDATE purchase_orders SET po_status = %s WHERE po_number = %s",
                            (target_status, po["po_number"]),
                        )
                    return PurchaseOrderService.get_purchase_order(po["po_number"])

                where_clause = "po_id = %s" if id_or_number.isdigit() else "po_number = %s"
                val = int(id_or_number) if id_or_number.isdigit() else id_or_number

                po = conn.execute(f"SELECT * FROM purchase_orders WHERE {where_clause} FOR UPDATE", (val,)).fetchone()
                if not po:
                    raise HTTPException(status_code=404, detail="Purchase order not found.")

                curr_status = po["status"].capitalize()
                if curr_status == target_status:
                    return PurchaseOrderService.get_purchase_order(str(po["po_id"]))

                if curr_status in ("Received", "Cancelled") and target_status in ("Received", "Draft"):
                    raise HTTPException(status_code=409, detail=f"Cannot change status of an already '{curr_status}' purchase order.")

                if target_status == "Received":
                    items = conn.execute("SELECT * FROM purchase_order_items WHERE po_id = %s FOR UPDATE", (po["po_id"],)).fetchall()
                    for item in items:
                        part_id = item["part_id"]
                        qty_ordered = item["ordered_quantity"]
                        qty_already_received = item.get("received_quantity", 0) or 0
                        qty_to_add = max(0, qty_ordered - qty_already_received)

                        if qty_to_add > 0:
                            conn.execute(
                                """INSERT INTO inventory 
                                   (part_id, current_stock, reserved_stock, available_stock, stock_in_transit, 
                                    reorder_point, safety_stock, maximum_stock, last_receipt_date, last_updated)
                                   VALUES (%s, %s, 0, %s, 0, 10, 5, 50, NOW(), NOW())
                                   ON CONFLICT (part_id) DO UPDATE
                                   SET current_stock = inventory.current_stock + EXCLUDED.current_stock,
                                       available_stock = inventory.available_stock + EXCLUDED.current_stock,
                                       stock_in_transit = GREATEST(0, COALESCE(inventory.stock_in_transit, 0) - EXCLUDED.current_stock),
                                       last_receipt_date = NOW(),
                                       last_updated = NOW()""",
                                (part_id, qty_to_add, qty_to_add),
                            )

                            try:
                                conn.execute(
                                    """INSERT INTO inventory_transactions 
                                       (part_id, transaction_type, quantity, reference_type, reference_id, transaction_date, notes)
                                       VALUES (%s, 'PO_RECEIPT', %s, 'PURCHASE_ORDER', %s, NOW(), %s)""",
                                    (part_id, qty_to_add, po["po_number"], f"Receipt of {qty_to_add} units from Purchase Order {po['po_number']}"),
                                )
                            except Exception as tx_err:
                                logger.debug(f"Inventory transaction notice: {tx_err}")

                            conn.execute(
                                """UPDATE purchase_order_items 
                                   SET received_quantity = ordered_quantity, 
                                       pending_quantity = 0, 
                                       item_status = 'Received' 
                                   WHERE po_item_id = %s""",
                                (item["po_item_id"],),
                            )

                    conn.execute("UPDATE purchase_orders SET status = 'Received', actual_delivery_date = NOW() WHERE po_id = %s", (po["po_id"],))
                else:
                    conn.execute("UPDATE purchase_orders SET status = %s WHERE po_id = %s", (target_status, po["po_id"]))

                return PurchaseOrderService.get_purchase_order(str(po["po_id"]))
