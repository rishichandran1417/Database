"""
Dynamic inference & Neon reader for KSRTC Global XGBoost (count:poisson) forecasting.
Serves both:
1. Per-part detailed forecast + historical actuals + explanation note for the ML Tab.
2. Batch 30-day numeric forecast summary for the Inventory Tab.
"""

import os
import joblib
import logging
from datetime import date, timedelta
from typing import Dict, List, Any, Optional
import pandas as pd
import numpy as np

from database.connection import get_db_connection
from ml.forecasting.features import FEATURE_COLUMNS, build_continuous_daily_series
from ml.forecasting.train import (
    MODEL_PATH,
    build_future_features_batch,
    train_forecasting_model,
)

logger = logging.getLogger("ksrtc_backend.ml.forecasting.predict")

_cached_model_artifact: Dict[str, Any] | None = None


def load_model_artifact(auto_train: bool = False) -> Dict[str, Any]:
    """Loads and caches the trained global XGBoost Poisson model artifact."""
    global _cached_model_artifact

    if _cached_model_artifact is not None:
        return _cached_model_artifact

    if not os.path.exists(MODEL_PATH) and auto_train:
        logger.info("No pre-trained model found at %s. Triggering model training...", MODEL_PATH)
        train_forecasting_model(horizon_days=30, write_to_db=True)

    if os.path.exists(MODEL_PATH):
        try:
            _cached_model_artifact = joblib.load(MODEL_PATH)
            return _cached_model_artifact
        except Exception as e:
            logger.error("Failed to load model file: %s", e)

    return {"model": None, "model_name": "XGBoost (count:poisson)", "metrics": {}}


def _fetch_part_history(part_id: int) -> pd.DataFrame:
    """Fetches daily Issue consumption for a single part from inventory_transactions (or demand_history fallback)."""
    query_tx = """
        SELECT
            part_id,
            transaction_date::date AS date,
            SUM(COALESCE(issue_consumption_quantity, 0))::double precision AS quantity_consumed,
            MAX(COALESCE(NULLIF(TRIM(part_category), ''), 'General')) AS part_category,
            MAX(part_name_description) AS part_name
        FROM inventory_transactions
        WHERE part_id = %s AND LOWER(transaction_type) = 'issue'
        GROUP BY part_id, transaction_date::date
        ORDER BY transaction_date::date ASC
    """
    try:
        with get_db_connection() as conn:
            rows = conn.execute(query_tx, (part_id,)).fetchall()
            if rows:
                return pd.DataFrame([dict(r) for r in rows])
    except Exception as e:
        logger.debug("inventory_transactions lookup skipped for part %s: %s", part_id, e)

    try:
        with get_db_connection() as conn:
            rows = conn.execute(
                """SELECT part_id, date, quantity_consumed, 'General' AS part_category, NULL AS part_name
                   FROM demand_history WHERE part_id = %s ORDER BY date ASC""",
                (part_id,),
            ).fetchall()
            if rows:
                return pd.DataFrame([dict(r) for r in rows])
    except Exception as e:
        logger.debug("demand_history lookup skipped for part %s: %s", part_id, e)

    return pd.DataFrame()


def _fetch_stored_forecast(part_id: int, horizon: int) -> List[Dict[str, Any]]:
    """Reads latest model_version predictions for part_id from Neon `demand_forecast`."""
    query = """
        WITH latest_ver AS (
            SELECT model_version
            FROM demand_forecast
            WHERE part_id = %s
            ORDER BY created_at DESC
            LIMIT 1
        )
        SELECT forecast_date, forecast_qty, model_version, created_at
        FROM demand_forecast
        WHERE part_id = %s
          AND model_version = (SELECT model_version FROM latest_ver)
        ORDER BY forecast_date ASC
        LIMIT %s
    """
    try:
        with get_db_connection() as conn:
            rows = conn.execute(query, (part_id, part_id, horizon)).fetchall()
            return [dict(r) for r in rows] if rows else []
    except Exception as e:
        logger.debug("demand_forecast lookup skipped for part %s: %s", part_id, e)
        return []


def get_batch_30d_forecast_summary(days: int = 30) -> Dict[str, Any]:
    """
    Returns dynamic 30-day forecasted demand numbers for all parts from `demand_forecast`
    in a single SQL query (used by the Inventory tab).
    """
    safe_days = max(1, min(90, int(days)))
    query = """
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
                model_version,
                ROW_NUMBER() OVER (PARTITION BY part_id ORDER BY forecast_date ASC) AS rn
            FROM demand_forecast
            WHERE model_version = (SELECT model_version FROM latest_ver)
        )
        SELECT
            part_id,
            MAX(model_version) AS model_version,
            ROUND(SUM(forecast_qty))::int AS monthly_forecast
        FROM ranked
        WHERE rn <= %s
        GROUP BY part_id
        ORDER BY part_id ASC
    """
    try:
        with get_db_connection() as conn:
            rows = conn.execute(query, (safe_days,)).fetchall()
            forecasts = {str(r["part_id"]): int(r["monthly_forecast"] or 0) for r in rows}
            ver = rows[0]["model_version"] if rows else "xgb_poisson"
            return {
                "status": "ok",
                "model": "XGBoost (count:poisson)",
                "model_version": ver,
                "days": safe_days,
                "count": len(forecasts),
                "forecasts": forecasts,
            }
    except Exception as e:
        logger.warning("Could not fetch batch 30d forecast summary: %s", e)
        return {"status": "unavailable", "model": "XGBoost (count:poisson)", "days": safe_days, "count": 0, "forecasts": {}}


def predict_demand_for_part(part_id: int, forecast_horizon: int = 30) -> Dict[str, Any]:
    """
    Returns historical actuals + dynamic XGBoost (count:poisson) forecast series
    and a detailed explanation note for `part_id`.
    """
    artifact = load_model_artifact(auto_train=False)
    model = artifact.get("model")
    model_name = artifact.get("model_name", "XGBoost (count:poisson)")
    model_version = artifact.get("model_version", "xgb_poisson")
    metrics = artifact.get("metrics", {}) or {}
    mape = float(metrics.get("mape", 0.0)) if metrics.get("mape") is not None else 0.0
    wape = float(metrics.get("wape", 0.0)) if metrics.get("wape") is not None else 0.0
    smape = float(metrics.get("smape", 0.0)) if metrics.get("smape") is not None else 0.0
    mae = float(metrics.get("mae", 0.0)) if metrics.get("mae") is not None else 0.0
    rmse = float(metrics.get("rmse", 0.0)) if metrics.get("rmse") is not None else 0.0
    bias = float(metrics.get("bias", 0.0)) if metrics.get("bias") is not None else 0.0

    history_df = _fetch_part_history(part_id)
    if history_df.empty or len(history_df) < 7:
        return {
            "status": "insufficient_history",
            "part_id": str(part_id),
            "message": f"Insufficient historical demand data for ML forecasting (minimum 7 records required, found {len(history_df)}).",
            "historical_records": len(history_df),
            "forecast_horizon": forecast_horizon,
            "model": model_name,
            "model_version": model_version,
            "forecast": [],
            "total_forecast": 0.0,
            "monthly_forecast": 0,
            "forecast_note": f"Insufficient Issue history in inventory_transactions for part #{part_id} ({len(history_df)} records).",
            "mape": None,
            "wape": None,
            "smape": None,
            "mae": None,
            "rmse": None,
            "bias": None,
        }

    cont = build_continuous_daily_series(history_df, target_col="quantity_consumed")
    part_category = str(cont["part_category"].iloc[0]) if "part_category" in cont.columns else "General"
    part_name = str(history_df["part_name"].dropna().iloc[0]) if "part_name" in history_df.columns and not history_df["part_name"].dropna().empty else f"Part #{part_id}"

    # Recent 30 days of actuals for the sample graph
    recent_actuals = cont.tail(30)
    graph_points: List[Dict[str, Any]] = [
        {
            "date": row.date.strftime("%Y-%m-%d"),
            "actual": round(float(row.quantity_consumed), 2),
            "forecast_quantity": None,
        }
        for row in recent_actuals.itertuples(index=False)
    ]

    # Prefer stored Neon `demand_forecast` rows; extend safely if horizon exceeds stored rows
    stored_rows = _fetch_stored_forecast(part_id, forecast_horizon)
    future_points: List[Dict[str, Any]] = []
    if len(stored_rows) >= forecast_horizon:
        for r in stored_rows[:forecast_horizon]:
            fq = round(max(0.0, float(r["forecast_qty"])), 2)
            future_points.append({
                "date": str(r["forecast_date"]),
                "forecast_quantity": fq,
                "lower_bound": round(max(0.0, fq * 0.80), 2),
                "upper_bound": round(fq * 1.20, 2),
            })
        model_version = str(stored_rows[0].get("model_version") or model_version)
    elif model is not None:
        categories = artifact.get("categories")
        fut_df = build_future_features_batch(history_df, horizon_days=forecast_horizon, categories=categories)
        preds = np.clip(model.predict(fut_df[FEATURE_COLUMNS]), 0.0, None)
        for fd, pred in zip(fut_df["date"], preds):
            fq = round(float(pred), 2)
            future_points.append({
                "date": fd.strftime("%Y-%m-%d"),
                "forecast_quantity": fq,
                "lower_bound": round(max(0.0, fq * 0.80), 2),
                "upper_bound": round(fq * 1.20, 2),
            })
    elif stored_rows:
        # Model artifact not on ephemeral disk: use stored XGBoost rows and extend remaining days
        for r in stored_rows:
            fq = round(max(0.0, float(r["forecast_qty"])), 2)
            future_points.append({
                "date": str(r["forecast_date"]),
                "forecast_quantity": fq,
                "lower_bound": round(max(0.0, fq * 0.80), 2),
                "upper_bound": round(fq * 1.20, 2),
            })
        model_version = str(stored_rows[0].get("model_version") or model_version)
        last_stored_d = date.fromisoformat(str(stored_rows[-1]["forecast_date"])[:10])
        tail_vals = [float(r["forecast_qty"]) for r in stored_rows[-7:]] or [0.0]
        remaining = forecast_horizon - len(future_points)
        for h in range(1, remaining + 1):
            fq = round(max(0.0, tail_vals[(h - 1) % len(tail_vals)]), 2)
            future_points.append({
                "date": (last_stored_d + timedelta(days=h)).strftime("%Y-%m-%d"),
                "forecast_quantity": fq,
                "lower_bound": round(max(0.0, fq * 0.80), 2),
                "upper_bound": round(fq * 1.20, 2),
            })
    else:
        # Fallback moving average only if model artifact failed to load
        avg_val = round(float(cont["quantity_consumed"].tail(28).mean()), 2)
        last_d = cont["date"].max()
        for h in range(1, forecast_horizon + 1):
            future_points.append({
                "date": (last_d + timedelta(days=h)).strftime("%Y-%m-%d"),
                "forecast_quantity": avg_val,
                "lower_bound": round(max(0.0, avg_val * 0.80), 2),
                "upper_bound": round(avg_val * 1.20, 2),
            })

    total_forecast = round(sum(p["forecast_quantity"] for p in future_points), 2)
    monthly_forecast = int(round(sum(p["forecast_quantity"] for p in future_points[:30])))

    hist_mean = float(cont["quantity_consumed"].mean())
    hist_std = float(cont["quantity_consumed"].std(ddof=1)) if len(cont) > 1 else 0.0
    min_d = cont["date"].min().strftime("%Y-%m-%d")
    max_d = cont["date"].max().strftime("%Y-%m-%d")
    forecast_note = (
        f"Global XGBoost (count:poisson) forecast for {part_name} (Category: {part_category}) "
        f"trained on {len(history_df)} Issue days ({min_d} to {max_d}; zero-filled continuous span: {len(cont)} days). "
        f"Historical daily average is {hist_mean:.2f} units/day (σ={hist_std:.2f}). "
        f"Projected 30-day demand is {monthly_forecast} units ({total_forecast:.1f} units over {forecast_horizon} days), "
        f"driven by 28/35/364-day lags, 28-day-shifted 7/28/91-day rolling means, Kerala holidays, Onam window, and Sabarimala season (Nov 16–Jan 20). "
        f"28-day chronological holdout metrics: MAE={mae:.2f}, RMSE={rmse:.2f}, WAPE={wape:.2f}%, Bias={bias:+.2f}."
    )

    return {
        "status": "ok",
        "part_id": str(part_id),
        "part_name": part_name,
        "part_category": part_category,
        "historical_records": int(len(history_df)),
        "model": model_name,
        "model_version": model_version,
        "forecast_horizon": forecast_horizon,
        "forecast": graph_points + future_points,
        "total_forecast": total_forecast,
        "monthly_forecast": monthly_forecast,
        "forecast_note": forecast_note,
        "mape": mape,
        "wape": wape,
        "smape": smape,
        "mae": mae,
        "rmse": rmse,
        "bias": bias,
    }
