"""
Inventory Service handling parts catalog, stock level calculations, and inventory transactions.
"""

import logging
import math
import time
import uuid
from typing import List, Optional, Dict, Any, Tuple
from fastapi import HTTPException, status
from psycopg import errors

from database.connection import get_db_connection, get_table_columns
from database.queries import (
    INVENTORY_FROM_JOIN,
    INVENTORY_SELECT_COLUMNS,
    SELECT_ALL_PARTS,
    SELECT_PART_BY_ID,
    INSERT_PART,
    DELETE_PART,
    SELECT_ALL_INVENTORY,
    SELECT_INVENTORY_BY_PART_ID,
    UPSERT_INVENTORY,
)
from schemas.inventory import (
    PartCreate,
    PartUpdate,
    PartResponse,
    InventoryUpdate,
    InventoryItemResponse,
    InventoryTransactionCreate,
    InventoryTransactionResponse,
)

logger = logging.getLogger("ksrtc_backend.services.inventory")
DEPOT_NAME = "KSRTC Central Stores"


def build_part_dict(r: dict) -> dict:
    item = dict(r)
    pid = item["part_id"]
    pnum = item["part_number"]
    pname = item["part_name"]
    cost = float(item["standard_cost"]) if item.get("standard_cost") is not None else 0.0
    cdate = item.get("created_date")

    item["id"] = pid
    item["sku"] = pnum
    item["name"] = pname
    item["unit_cost"] = cost
    item["created_at"] = cdate
    return item


DEFAULT_SERVICE_LEVEL_PCT = 95.0
DEFAULT_Z_SCORE = 1.645


def _fetch_dynamic_forecast_inputs(conn, part_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """
    Fetches per-part XGBoost 30-day forecast stats (`demand_forecast`),
    historical daily demand variability (`inventory_transactions`),
    and service level (`part_parameters`) in batch SQL queries.
    """
    if not part_ids:
        return {}

    result: Dict[int, Dict[str, Any]] = {int(pid): {} for pid in part_ids}

    # 1. XGBoost 30-day predictions from demand_forecast
    df_cols = get_table_columns(conn, "demand_forecast")
    if {"part_id", "forecast_date", "forecast_qty", "model_version", "created_at"}.issubset(df_cols):
        fc_rows = conn.execute(
            """
            WITH latest_ver AS (
                SELECT model_version
                FROM demand_forecast
                ORDER BY created_at DESC
                LIMIT 1
            ),
            ranked AS (
                SELECT
                    part_id,
                    forecast_qty,
                    ROW_NUMBER() OVER (PARTITION BY part_id ORDER BY forecast_date ASC) AS rn
                FROM demand_forecast
                WHERE part_id = ANY(%s)
                  AND model_version = (SELECT model_version FROM latest_ver)
            )
            SELECT
                part_id,
                AVG(forecast_qty)::double precision AS avg_daily_forecast,
                SUM(forecast_qty)::double precision AS monthly_forecast,
                COALESCE(STDDEV_SAMP(forecast_qty), 0.0)::double precision AS forecast_std,
                COUNT(*) AS forecast_days
            FROM ranked
            WHERE rn <= 30
            GROUP BY part_id
            """,
            (part_ids,),
        ).fetchall()
        for r in fc_rows:
            pid = int(r["part_id"])
            result[pid]["avg_daily_forecast"] = float(r["avg_daily_forecast"]) if r["avg_daily_forecast"] is not None else None
            result[pid]["monthly_forecast"] = float(r["monthly_forecast"]) if r["monthly_forecast"] is not None else None
            result[pid]["forecast_std"] = float(r["forecast_std"]) if r["forecast_std"] is not None else 0.0

    # 2. Historical daily Issue variability from inventory_transactions (zero-filled over global [min_dt, max_dt] span)
    tx_cols = get_table_columns(conn, "inventory_transactions")
    if {"part_id", "transaction_type", "transaction_date", "issue_consumption_quantity"}.issubset(tx_cols):
        std_rows = conn.execute(
            """
            WITH bounds AS (
                SELECT
                    MIN(transaction_date::date) AS min_dt,
                    MAX(transaction_date::date) AS max_dt
                FROM inventory_transactions
                WHERE LOWER(transaction_type) = 'issue'
            ),
            span AS (
                SELECT GREATEST(1, (max_dt - min_dt) + 1)::double precision AS n_days
                FROM bounds
                WHERE min_dt IS NOT NULL AND max_dt IS NOT NULL
            ),
            daily AS (
                SELECT
                    part_id,
                    transaction_date::date AS dt,
                    SUM(COALESCE(issue_consumption_quantity, 0))::double precision AS daily_qty
                FROM inventory_transactions
                WHERE part_id = ANY(%s)
                  AND LOWER(transaction_type) = 'issue'
                GROUP BY part_id, transaction_date::date
            )
            SELECT
                d.part_id,
                SQRT(
                    GREATEST(
                        0.0,
                        (SUM(d.daily_qty * d.daily_qty) - (SUM(d.daily_qty) * SUM(d.daily_qty)) / s.n_days)
                        / NULLIF(s.n_days - 1.0, 0.0)
                    )
                )::double precision AS hist_daily_std
            FROM daily d
            CROSS JOIN span s
            GROUP BY d.part_id, s.n_days
            """,
            (part_ids,),
        ).fetchall()
        for r in std_rows:
            pid = int(r["part_id"])
            if r["hist_daily_std"] is not None:
                result[pid]["hist_daily_std"] = float(r["hist_daily_std"])

    # 3. Service level / z-score from part_parameters (if available)
    pp_cols = get_table_columns(conn, "part_parameters")
    if {"part_id", "target_service_level_pct", "z_score"}.issubset(pp_cols):
        pp_rows = conn.execute(
            """
            SELECT part_id, target_service_level_pct, z_score
            FROM part_parameters
            WHERE part_id = ANY(%s)
            """,
            (part_ids,),
        ).fetchall()
        for r in pp_rows:
            pid = int(r["part_id"])
            if r["target_service_level_pct"] is not None:
                result[pid]["service_level_pct"] = float(r["target_service_level_pct"])
            if r["z_score"] is not None:
                result[pid]["z_score"] = float(r["z_score"])

    return result


def build_inventory_dict(r: dict, forecast_inputs: Optional[Dict[str, Any]] = None) -> dict:
    item = dict(r)
    qty = int(item.get("current_stock") if item.get("current_stock") is not None else 0)
    lead_time = item.get("lead_time_days")
    lead_time_val = int(lead_time) if (lead_time is not None and int(lead_time) > 0) else None

    fc = forecast_inputs or {}
    avg_daily = fc.get("avg_daily_forecast")
    monthly_fc = fc.get("monthly_forecast")
    if fc.get("hist_daily_std") is not None:
        demand_std = fc.get("hist_daily_std")
        demand_variability_source = "historical_zero_filled_daily_issues"
    elif fc.get("forecast_std") is not None:
        demand_std = fc.get("forecast_std")
        demand_variability_source = "xgboost_forecast_std_fallback"
    else:
        demand_std = None
        demand_variability_source = "unavailable"

    if fc.get("service_level_pct") is not None or fc.get("z_score") is not None:
        service_level_pct = float(fc.get("service_level_pct") or DEFAULT_SERVICE_LEVEL_PCT)
        z_score = float(fc.get("z_score") or DEFAULT_Z_SCORE)
        service_level_source = "part_parameters"
    else:
        service_level_pct = DEFAULT_SERVICE_LEVEL_PCT
        z_score = DEFAULT_Z_SCORE
        service_level_source = "default_95_pct_assumption"

    missing_inputs: List[str] = []
    if avg_daily is None or avg_daily <= 0:
        missing_inputs.append("xgboost_forecast_demand")
    if lead_time_val is None:
        missing_inputs.append("lead_time_days")
    if demand_std is None:
        missing_inputs.append("demand_variability")

    item["forecast_demand_30d"] = round(monthly_fc, 2) if monthly_fc is not None else None
    item["avg_daily_forecast_demand"] = round(avg_daily, 4) if avg_daily is not None else None
    item["demand_std_dev"] = round(demand_std, 4) if demand_std is not None else None
    item["demand_variability_source"] = demand_variability_source
    item["service_level_pct"] = service_level_pct
    item["z_score"] = z_score
    item["service_level_source"] = service_level_source
    item["depot"] = DEPOT_NAME
    item["is_read_only"] = True
    item["missing_inputs"] = missing_inputs

    if missing_inputs:
        item["safety_stock"] = None
        item["safetyStock"] = None
        item["reorder_point"] = None
        item["reorderPoint"] = None
        item["daysOfSupply"] = None
        item["status"] = "Unavailable"
        item["stockoutRisk"] = "Unknown"
        item["calculation_status"] = "missing_inputs"
    else:
        safety = int(math.ceil(z_score * float(demand_std) * math.sqrt(lead_time_val)))
        reorder = int(math.ceil(float(avg_daily) * lead_time_val)) + safety
        dos = round(qty / float(avg_daily), 1) if qty > 0 else 0.0

        if qty <= safety:
            st = "Critical"
            risk = "High"
        elif qty <= reorder:
            st = "Warning"
            risk = "Medium"
        else:
            st = "Healthy"
            risk = "Low"

        item["safety_stock"] = safety
        item["safetyStock"] = safety
        item["reorder_point"] = reorder
        item["reorderPoint"] = reorder
        item["daysOfSupply"] = dos
        item["status"] = st
        item["stockoutRisk"] = risk
        item["calculation_status"] = "ok"

    return item


INVENTORY_SORT_COLUMNS: Dict[str, str] = {
    "part_id": "p.part_id",
    "part_number": "p.part_number",
    "sku": "p.part_number",
    "part_name": "p.part_name",
    "name": "p.part_name",
    "category": "p.category",
    "criticality": "COALESCE(p.criticality, 'Essential')",
    "standard_cost": "COALESCE(p.standard_cost, 0.0)",
    "unit_cost": "COALESCE(p.standard_cost, 0.0)",
    "current_stock": "COALESCE(i.current_stock, 0)",
    "quantity": "COALESCE(i.current_stock, 0)",
    "reorder_point": "COALESCE(i.reorder_point, p.reorder_point, 10)",
    "safety_stock": "COALESCE(i.safety_stock, p.safety_stock, 5)",
    "inventory_value": "COALESCE(i.inventory_value, COALESCE(i.current_stock, 0) * COALESCE(p.standard_cost, 0.0))",
    "last_updated": "COALESCE(i.last_updated, p.created_date)",
}


def _build_inventory_filters(
    search: Optional[str],
    category: Optional[str],
    criticality: Optional[str],
    status_filter: Optional[str],
) -> Tuple[str, List[Any]]:
    """Builds parameterized WHERE clauses for inventory queries."""
    clauses: List[str] = ["1=1"]
    params: List[Any] = []

    if search and search.strip():
        pattern = f"%{search.strip()}%"
        clauses.append("(p.part_name ILIKE %s OR p.part_number ILIKE %s OR p.category ILIKE %s)")
        params.extend([pattern, pattern, pattern])

    if category and category.strip():
        clauses.append("LOWER(p.category) = LOWER(%s)")
        params.append(category.strip())

    if criticality and criticality.strip():
        clauses.append("LOWER(COALESCE(p.criticality, 'Essential')) = LOWER(%s)")
        params.append(criticality.strip())

    if status_filter and status_filter.strip():
        st = status_filter.strip().lower()
        if st == "critical":
            clauses.append("COALESCE(i.current_stock, 0) <= COALESCE(i.safety_stock, p.safety_stock, 5)")
        elif st == "warning":
            clauses.append(
                "COALESCE(i.current_stock, 0) > COALESCE(i.safety_stock, p.safety_stock, 5) "
                "AND COALESCE(i.current_stock, 0) <= COALESCE(i.reorder_point, p.reorder_point, 10)"
            )
        elif st == "healthy":
            clauses.append("COALESCE(i.current_stock, 0) > COALESCE(i.reorder_point, p.reorder_point, 10)")

    return " AND ".join(clauses), params


class InventoryService:
    @staticmethod
    def get_parts(category: Optional[str] = None, criticality: Optional[str] = None, search: Optional[str] = None) -> List[dict]:
        query = SELECT_ALL_PARTS
        params = []
        if category:
            query += " AND LOWER(category) = LOWER(%s)"
            params.append(category)
        if criticality:
            query += " AND LOWER(criticality) = LOWER(%s)"
            params.append(criticality)
        if search:
            query += " AND (LOWER(part_name) LIKE LOWER(%s) OR LOWER(part_number) LIKE LOWER(%s))"
            params.extend([f"%{search}%", f"%{search}%"])
        query += " ORDER BY part_name ASC"

        with get_db_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [build_part_dict(dict(r)) for r in rows]

    @staticmethod
    def get_part_by_id(part_id: int) -> dict:
        with get_db_connection() as conn:
            part = conn.execute(SELECT_PART_BY_ID, (part_id,)).fetchone()
            if not part:
                raise HTTPException(status_code=404, detail=f"Part with id {part_id} not found.")
            return build_part_dict(dict(part))

    @staticmethod
    def create_part(payload: PartCreate) -> dict:
        pnum = payload.part_number or payload.sku
        pname = payload.part_name or payload.name
        cost = payload.standard_cost if payload.standard_cost is not None else (payload.unit_cost or 0.0)

        try:
            with get_db_connection() as conn:
                with conn.transaction():
                    part = conn.execute(
                        INSERT_PART,
                        (
                            pnum.strip(),
                            pname.strip(),
                            payload.category.strip(),
                            payload.sub_category,
                            payload.description,
                            payload.unit_of_measure or "Each",
                            payload.criticality or "Essential",
                            payload.vehicle_system,
                            cost,
                            payload.minimum_order_quantity or 1,
                            payload.reorder_point or 10,
                            payload.safety_stock or 5,
                            payload.lead_time_days or 7,
                            payload.annual_demand or 0.0,
                            payload.active_status or "Active",
                        ),
                    ).fetchone()

                    # Initialize inventory record
                    conn.execute(
                        """INSERT INTO inventory 
                           (part_id, current_stock, reserved_stock, available_stock, stock_in_transit, 
                            reorder_point, safety_stock, maximum_stock, average_unit_cost, inventory_value, last_updated)
                           VALUES (%s, 0, 0, 0, 0, %s, %s, 50, %s, 0.0, NOW())
                           ON CONFLICT (part_id) DO NOTHING""",
                        (part["part_id"], payload.reorder_point or 10, payload.safety_stock or 5, cost),
                    )
                    return build_part_dict(dict(part))
        except errors.UniqueViolation:
            raise HTTPException(status_code=409, detail=f"A part with part_number '{pnum}' already exists.")

    @staticmethod
    def update_part(part_id: int, payload: PartUpdate) -> dict:
        with get_db_connection() as conn:
            existing = conn.execute(SELECT_PART_BY_ID, (part_id,)).fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail=f"Part with id {part_id} not found.")

            update_data = payload.model_dump(exclude_unset=True)
            if not update_data:
                return build_part_dict(dict(existing))

            db_update = {}
            for k, v in update_data.items():
                if k == "sku":
                    db_update["part_number"] = v
                elif k == "name":
                    db_update["part_name"] = v
                elif k == "unit_cost":
                    db_update["standard_cost"] = v
                else:
                    db_update[k] = v

            set_clauses = [f"{k} = %s" for k in db_update.keys()]
            values = list(db_update.values())
            values.append(part_id)

            query = f"UPDATE parts SET {', '.join(set_clauses)} WHERE part_id = %s RETURNING *"
            try:
                updated = conn.execute(query, values).fetchone()
                conn.commit()
                return build_part_dict(dict(updated))
            except errors.UniqueViolation:
                raise HTTPException(status_code=409, detail="Part number already exists on another part.")

    @staticmethod
    def delete_part(part_id: int) -> None:
        with get_db_connection() as conn:
            with conn.transaction():
                deleted = conn.execute(DELETE_PART, (part_id,)).fetchone()
                if not deleted:
                    raise HTTPException(status_code=404, detail=f"Part with id {part_id} not found.")

    @staticmethod
    def get_inventory(
        limit: int = 25,
        offset: int = 0,
        search: Optional[str] = None,
        category: Optional[str] = None,
        criticality: Optional[str] = None,
        status_filter: Optional[str] = None,
        sort_by: str = "part_name",
        sort_order: str = "asc",
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        req_id = request_id or uuid.uuid4().hex[:12]
        t_start = time.perf_counter()

        sort_col = INVENTORY_SORT_COLUMNS.get(sort_by, "p.part_name")
        direction = "DESC" if str(sort_order).lower() == "desc" else "ASC"
        # status_filter is evaluated against dynamically calculated status after XGBoost enrichment
        where_sql, params = _build_inventory_filters(search, category, criticality, None)

        if status_filter and status_filter.strip():
            query = f"""
                SELECT
                    {INVENTORY_SELECT_COLUMNS}
                {INVENTORY_FROM_JOIN}
                WHERE {where_sql}
                ORDER BY {sort_col} {direction}, p.part_id ASC
            """
            query_params = params
        else:
            query = f"""
                SELECT
                    {INVENTORY_SELECT_COLUMNS},
                    COUNT(*) OVER() AS _total_count
                {INVENTORY_FROM_JOIN}
                WHERE {where_sql}
                ORDER BY {sort_col} {direction}, p.part_id ASC
                LIMIT %s OFFSET %s
            """
            query_params = [*params, limit, offset]

        t_before_conn = time.perf_counter()
        with get_db_connection() as conn:
            t_after_conn = time.perf_counter()
            conn_acquire_ms = (t_after_conn - t_before_conn) * 1000.0

            t_before_sql = time.perf_counter()
            rows = conn.execute(query, query_params).fetchall()
            part_ids = [int(r["part_id"]) for r in rows]
            fc_map = _fetch_dynamic_forecast_inputs(conn, part_ids)
            if status_filter and status_filter.strip():
                total = 0  # computed after dynamic status filtering
            elif rows:
                total = int(rows[0]["_total_count"])
            elif offset > 0:
                count_row = conn.execute(
                    f"SELECT COUNT(*) AS total {INVENTORY_FROM_JOIN} WHERE {where_sql}",
                    params,
                ).fetchone()
                total = int(count_row["total"]) if count_row else 0
            else:
                total = 0
            t_after_sql = time.perf_counter()
            sql_exec_ms = (t_after_sql - t_before_sql) * 1000.0

        t_before_ser = time.perf_counter()
        enriched = []
        for r in rows:
            row_dict = dict(r)
            row_dict.pop("_total_count", None)
            pid = int(row_dict["part_id"])
            item_dict = build_inventory_dict(row_dict, fc_map.get(pid))
            enriched.append(item_dict)

        if status_filter and status_filter.strip():
            target_st = status_filter.strip().lower()
            enriched = [it for it in enriched if (it.get("status") or "").lower() == target_st]
            total = len(enriched)
            enriched = enriched[offset : offset + limit]

        items = [InventoryItemResponse.model_validate(it) for it in enriched]
        t_after_ser = time.perf_counter()
        serialize_ms = (t_after_ser - t_before_ser) * 1000.0
        total_ms = (t_after_ser - t_start) * 1000.0

        logger.info(
            "inventory.list request_id=%s total=%d returned=%d limit=%d offset=%d "
            "conn_acquire_ms=%.2f sql_exec_ms=%.2f serialize_ms=%.2f total_ms=%.2f",
            req_id,
            total,
            len(items),
            limit,
            offset,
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
    def get_inventory_for_part(part_id: int) -> dict:
        with get_db_connection() as conn:
            row = conn.execute(SELECT_INVENTORY_BY_PART_ID, (part_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Inventory for part id {part_id} not found.")
            fc_map = _fetch_dynamic_forecast_inputs(conn, [part_id])
            return build_inventory_dict(dict(row), fc_map.get(part_id))

    @staticmethod
    def update_inventory(part_id: int, payload: InventoryUpdate) -> dict:
        with get_db_connection() as conn:
            with conn.transaction():
                part = conn.execute(SELECT_PART_BY_ID, (part_id,)).fetchone()
                if not part:
                    raise HTTPException(status_code=404, detail=f"Part with id {part_id} not found.")

                existing = conn.execute("SELECT * FROM inventory WHERE part_id = %s", (part_id,)).fetchone()
                old_qty = existing["current_stock"] if existing else 0

                cur_qty = payload.current_stock if payload.current_stock is not None else (existing["current_stock"] if existing else 0)
                reorder = payload.reorder_point if payload.reorder_point is not None else (existing["reorder_point"] if existing else (part["reorder_point"] or 10))
                safety = payload.safety_stock if payload.safety_stock is not None else (existing["safety_stock"] if existing else (part["safety_stock"] or 5))
                max_stk = payload.maximum_stock if payload.maximum_stock is not None else (existing["maximum_stock"] if existing else 50)
                res_stk = payload.reserved_stock if payload.reserved_stock is not None else (existing["reserved_stock"] if existing else 0)
                in_transit = payload.stock_in_transit if payload.stock_in_transit is not None else (existing["stock_in_transit"] if existing else 0)
                avg_cost = payload.average_unit_cost if payload.average_unit_cost is not None else (existing["average_unit_cost"] if existing else float(part["standard_cost"] or 0))
                avail_stk = max(0, cur_qty - res_stk)
                inv_val = round(cur_qty * avg_cost, 2)

                conn.execute(
                    UPSERT_INVENTORY,
                    (part_id, cur_qty, res_stk, avail_stk, in_transit, reorder, safety, max_stk, avg_cost, inv_val),
                )

                qty_diff = cur_qty - old_qty
                if qty_diff != 0:
                    try:
                        conn.execute(
                            """INSERT INTO inventory_transactions 
                               (part_id, transaction_type, quantity, reference_type, reference_id, notes)
                               VALUES (%s, 'ADJUSTMENT', %s, 'MANUAL_AUDIT', 'STOCK_UPDATE', 'Manual stock level adjustment')""",
                            (part_id, qty_diff),
                        )
                    except Exception as tx_err:
                        logger.debug(f"inventory_transactions record notice: {tx_err}")

                return InventoryService.get_inventory_for_part(part_id)
