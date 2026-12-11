"""
Purchase Orders API Router.
"""

import uuid
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from utils.validation import verify_api_key
from services.purchase_order_service import PurchaseOrderService
from schemas.purchase_order import (
    PaginatedPurchaseOrderResponse,
    PurchaseOrderCreate,
    PurchaseOrderResponse,
    PurchaseOrderStatusUpdate,
    PurchaseOrderSummaryResponse,
    PurchaseOrderUpdate,
)
from database.connection import get_db_connection, get_table_columns

router = APIRouter(tags=["Purchase Orders"])


@router.get("/purchase-orders", response_model=PaginatedPurchaseOrderResponse)
def get_purchase_orders(
    request: Request,
    response: Response,
    limit: int = Query(25, ge=1, le=100, description="Page size (default 25, max 100)"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    status: Optional[str] = Query(None, description="Filter by status (e.g. Open, Partially Received, Received, Overdue)"),
    search: Optional[str] = Query(None, description="Search by PO number or vendor name/code"),
    vendor_id: Optional[int] = Query(None, description="Filter by vendor_id"),
    overdue_only: bool = Query(False, description="Only return overdue open purchase orders"),
    sort_by: str = Query("po_id", description="Sort field"),
    sort_order: str = Query("desc", description="Sort direction: asc or desc"),
    include_items: bool = Query(True, description="Include nested line items"),
):
    req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    result = PurchaseOrderService.get_purchase_orders(
        limit=limit,
        offset=offset,
        status=status,
        search=search,
        vendor_id=vendor_id,
        overdue_only=overdue_only,
        sort_by=sort_by,
        sort_order=sort_order,
        include_items=include_items,
        request_id=req_id,
    )
    response.headers["X-Total-Count"] = str(result["total"])
    response.headers["X-Request-ID"] = req_id
    return result


@router.get("/purchase-orders/summary", response_model=PurchaseOrderSummaryResponse)
@router.get("/purchase-orders/kpis", response_model=PurchaseOrderSummaryResponse, include_in_schema=False)
def get_purchase_order_summary(request: Request, response: Response):
    req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    response.headers["X-Request-ID"] = req_id
    return PurchaseOrderService.get_purchase_order_summary(request_id=req_id)


@router.get("/purchase-orders/{id_or_number}", response_model=PurchaseOrderResponse)
def get_purchase_order(id_or_number: str):
    return PurchaseOrderService.get_purchase_order(id_or_number)


@router.post("/purchase-orders", response_model=PurchaseOrderResponse, status_code=201, dependencies=[Depends(verify_api_key)])
def create_purchase_order(payload: PurchaseOrderCreate):
    return PurchaseOrderService.create_purchase_order(payload)


@router.put("/purchase-orders/{id_or_number}", response_model=PurchaseOrderResponse, dependencies=[Depends(verify_api_key)])
def update_purchase_order(id_or_number: str, payload: PurchaseOrderUpdate):
    with get_db_connection() as conn:
        with conn.transaction():
            po_cols = get_table_columns(conn, "purchase_orders")
            has_po_id = "po_id" in po_cols
            where_clause = "po_id = %s" if (has_po_id and id_or_number.isdigit()) else "po_number = %s"
            val = int(id_or_number) if (has_po_id and id_or_number.isdigit()) else id_or_number
            po = conn.execute(f"SELECT * FROM purchase_orders WHERE {where_clause}", (val,)).fetchone()
            if not po:
                raise HTTPException(status_code=404, detail="Purchase order not found.")

            update_data = payload.model_dump(exclude_unset=True)
            db_update = {}
            for k, v in update_data.items():
                if k in ("supplier_id",):
                    db_update["vendor_id"] = v
                elif k in ("expected_date", "expected_delivery_date"):
                    col = "expected_delivery_date" if has_po_id else "promised_delivery_date"
                    db_update[col] = v
                elif k == "status" and not has_po_id:
                    db_update["po_status"] = v
                elif k in po_cols:
                    db_update[k] = v

            id_col = "po_id" if has_po_id else "po_number"
            id_val = po[id_col]
            if db_update:
                set_clauses = [f"{k} = %s" for k in db_update.keys()]
                vals = list(db_update.values())
                vals.append(id_val)
                conn.execute(f"UPDATE purchase_orders SET {', '.join(set_clauses)} WHERE {id_col} = %s", vals)

            return PurchaseOrderService.get_purchase_order(str(id_val))


@router.patch("/purchase-orders/{id_or_number}/status", response_model=PurchaseOrderResponse, dependencies=[Depends(verify_api_key)])
def update_purchase_order_status(id_or_number: str, payload: PurchaseOrderStatusUpdate):
    return PurchaseOrderService.update_purchase_order_status(id_or_number, payload)
