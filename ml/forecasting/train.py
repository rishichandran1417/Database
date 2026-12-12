"""
Global XGBoost (objective='count:poisson') training & Neon persistence pipeline.
Builds daily zero-filled demand per part from inventory_transactions, evaluates on
a chronological 28-day holdout, retrains on 100% of history, and writes future
daily forecasts to Neon table `demand_forecast`.
"""

import os
import joblib
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
import pandas as pd
import numpy as np

from database.connection import get_db_connection
from ml.forecasting.features import (
    FEATURE_COLUMNS,
    add_calendar_features,
    build_continuous_daily_series,
    build_time_series_features,
)
from ml.forecasting.evaluation import evaluate_forecast

logger = logging.getLogger("ksrtc_backend.ml.forecasting.train")

MODEL_DIR = os.path.join(os.path.dirname(__file__), "models")
os.makedirs(MODEL_DIR, exist_ok=True)
MODEL_PATH = os.path.join(MODEL_DIR, "xgboost_demand_model.joblib")

DEMAND_FORECAST_DDL = """
CREATE TABLE IF NOT EXISTS demand_forecast (
    part_id INT NOT NULL,
    forecast_date DATE NOT NULL,
    forecast_qty DOUBLE PRECISION NOT NULL CHECK (forecast_qty >= 0),
    model_version VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (part_id, forecast_date, model_version)
);
CREATE INDEX IF NOT EXISTS idx_demand_forecast_part_latest
    ON demand_forecast(part_id, created_at DESC, forecast_date ASC);
"""


def fetch_historical_demand_df() -> pd.DataFrame:
    """
    Fetches daily Issue consumption per part from `inventory_transactions`.
    Falls back to `demand_history` only if `inventory_transactions` is unavailable.
    """
    query_tx = """
        SELECT
            part_id,
            transaction_date::date AS date,
            SUM(COALESCE(issue_consumption_quantity, 0))::double precision AS quantity_consumed,
            MAX(COALESCE(NULLIF(TRIM(part_category), ''), 'General')) AS part_category
        FROM inventory_transactions
        WHERE LOWER(transaction_type) = 'issue'
        GROUP BY part_id, transaction_date::date
        ORDER BY transaction_date::date ASC, part_id ASC
    """
    try:
        with get_db_connection() as conn:
            rows = conn.execute(query_tx).fetchall()
            if rows:
                return pd.DataFrame([dict(r) for r in rows])
    except Exception as e:
        logger.warning(f"Could not fetch from inventory_transactions ({e}); trying demand_history.")

    try:
        with get_db_connection() as conn:
            rows = conn.execute(
                "SELECT part_id, date, quantity_consumed, 'General' AS part_category FROM demand_history ORDER BY date ASC, part_id ASC"
            ).fetchall()
            if rows:
                return pd.DataFrame([dict(r) for r in rows])
    except Exception as e:
        logger.warning(f"Could not fetch from demand_history ({e}); returning empty DataFrame.")

    return pd.DataFrame(columns=["part_id", "date", "quantity_consumed", "part_category"])


def build_future_features_batch(
    history_df: pd.DataFrame,
    horizon_days: int = 30,
    categories: List[str] | None = None,
) -> pd.DataFrame:
    """
    Builds future feature rows for all parts for `max_date + 1` .. `max_date + horizon_days`.
    For days 1..28, lag_28, lag_35, lag_364, and shifted rolling means use strictly observed history.
    """
    cont = build_continuous_daily_series(history_df, target_col="quantity_consumed")
    max_date = cont["date"].max()
    all_parts = sorted(cont["part_id"].unique().tolist())
    cat_map = cont.groupby("part_id")["part_category"].first().to_dict()

    # Pivot to (date x part_id) matrix for fast vectorized lag lookups
    mat = cont.pivot(index="date", columns="part_id", values="quantity_consumed").sort_index().fillna(0.0)
    future_dates = [max_date + pd.Timedelta(days=h) for h in range(1, horizon_days + 1)]

    rows = []
    for fd in future_dates:
        d28 = fd - pd.Timedelta(days=28)
        d35 = fd - pd.Timedelta(days=35)
        d364 = fd - pd.Timedelta(days=364)

        # If forecast horizon > 28, d28 may be > max_date; clamp to latest available date
        ref28 = min(d28, max_date)
        lag28_s = mat.loc[ref28] if ref28 in mat.index else pd.Series(0.0, index=all_parts)
        lag35_s = mat.loc[d35] if d35 in mat.index else pd.Series(np.nan, index=all_parts)
        lag364_s = mat.loc[d364] if d364 in mat.index else pd.Series(np.nan, index=all_parts)

        r7 = mat.loc[(mat.index > ref28 - pd.Timedelta(days=7)) & (mat.index <= ref28)].mean()
        r28 = mat.loc[(mat.index > ref28 - pd.Timedelta(days=28)) & (mat.index <= ref28)].mean()
        r91 = mat.loc[(mat.index > ref28 - pd.Timedelta(days=91)) & (mat.index <= ref28)].mean()

        for pid in all_parts:
            rows.append({
                "part_id": int(pid),
                "part_category": cat_map.get(pid, "General"),
                "date": fd,
                "lag_28": float(lag28_s.get(pid, 0.0)),
                "lag_35": float(lag35_s.get(pid, np.nan)),
                "lag_364": float(lag364_s.get(pid, np.nan)),
                "rolling_mean_7_shift_28": float(r7.get(pid, 0.0)),
                "rolling_mean_28_shift_28": float(r28.get(pid, 0.0)),
                "rolling_mean_91_shift_28": float(r91.get(pid, 0.0)),
            })

    fut = pd.DataFrame(rows)
    fut = add_calendar_features(fut)
    if categories is not None:
        fut["part_category"] = pd.Categorical(fut["part_category"], categories=categories)
    return fut


def _make_xgb_poisson():
    import xgboost as xgb
    return xgb.XGBRegressor(
        objective="count:poisson",
        n_estimators=220,
        max_depth=6,
        learning_rate=0.05,
        subsample=0.85,
        colsample_bytree=0.85,
        min_child_weight=5,
        tree_method="hist",
        enable_categorical=True,
        random_state=42,
        n_jobs=-1,
    )


def train_forecasting_model(
    horizon_days: int = 30,
    write_to_db: bool = True,
) -> Dict[str, Any]:
    """
    Trains one global XGBoost (count:poisson) model across all parts from `inventory_transactions`,
    evaluates on a 28-day chronological holdout, retrains on 100% of history, saves the model
    artifact, and writes future daily predictions to `demand_forecast`.
    """
    logger.info("Starting Global XGBoost (count:poisson) demand forecasting pipeline...")
    df_raw = fetch_historical_demand_df()
    if df_raw.empty or len(df_raw) < 35:
        logger.warning("Insufficient historical demand data to train global XGBoost model.")
        return {"status": "skipped", "reason": "Insufficient data"}

    df_feat = build_time_series_features(df_raw, target_col="quantity_consumed", fill_missing_days=True)
    df_train_ready = df_feat.dropna(subset=["lag_28"]).copy()
    categories = list(df_train_ready["part_category"].cat.categories)

    # 28-day chronological holdout validation
    max_date = df_train_ready["date"].max()
    val_cutoff = max_date - pd.Timedelta(days=27)
    train_split = df_train_ready[df_train_ready["date"] < val_cutoff]
    val_split = df_train_ready[df_train_ready["date"] >= val_cutoff]

    val_metrics: Dict[str, Any] = {"mae": 0.0, "rmse": 0.0, "mape": 0.0, "wape": 0.0, "smape": 0.0, "bias": 0.0}
    if not train_split.empty and not val_split.empty:
        val_model = _make_xgb_poisson()
        val_model.fit(train_split[FEATURE_COLUMNS], train_split["quantity_consumed"])
        val_preds = np.clip(val_model.predict(val_split[FEATURE_COLUMNS]), 0.0, None)
        val_metrics = evaluate_forecast(val_split["quantity_consumed"].to_numpy(), val_preds)

    # Final fit on 100% of history
    final_model = _make_xgb_poisson()
    final_model.fit(df_train_ready[FEATURE_COLUMNS], df_train_ready["quantity_consumed"])

    model_version = f"xgb_poisson_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    artifact = {
        "model": final_model,
        "model_name": "XGBoost (count:poisson)",
        "model_version": model_version,
        "feature_columns": FEATURE_COLUMNS,
        "categories": categories,
        "metrics": val_metrics,
        "max_train_date": str(max_date.date()),
        "total_training_rows": int(len(df_train_ready)),
        "total_parts": int(df_train_ready["part_id"].nunique()),
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }
    joblib.dump(artifact, MODEL_PATH)

    # Generate future predictions for all parts
    fut_df = build_future_features_batch(df_raw, horizon_days=horizon_days, categories=categories)
    fut_preds = np.clip(final_model.predict(fut_df[FEATURE_COLUMNS]), 0.0, None)
    fut_df["forecast_qty"] = np.round(fut_preds, 4)

    rows_written = 0
    if write_to_db:
        try:
            with get_db_connection() as conn:
                with conn.transaction():
                    conn.execute(DEMAND_FORECAST_DDL)
                    records = [
                        (int(r.part_id), r.date.date(), float(r.forecast_qty), model_version)
                        for r in fut_df.itertuples(index=False)
                    ]
                    with conn.cursor() as cur:
                        cur.executemany(
                            """
                            INSERT INTO demand_forecast (part_id, forecast_date, forecast_qty, model_version)
                            VALUES (%s, %s, %s, %s)
                            ON CONFLICT (part_id, forecast_date, model_version)
                            DO UPDATE SET forecast_qty = EXCLUDED.forecast_qty, created_at = NOW()
                            """,
                            records,
                        )
                    rows_written = len(records)
            try:
                with get_db_connection() as conn2:
                    with conn2.transaction():
                        conn2.execute(
                            """
                            INSERT INTO model_runs (model_name, model_version, status, metrics_json)
                            VALUES (%s, %s, %s, %s::jsonb)
                            """,
                            ("XGBoost (count:poisson)", model_version, "success", pd.Series(val_metrics).to_json()),
                        )
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"Could not persist demand_forecast / model_runs to DB: {e}")

    logger.info(
        f"Trained {model_version}: parts={artifact['total_parts']}, rows_written={rows_written}, metrics={val_metrics}"
    )
    return {
        "status": "success",
        "model_name": "XGBoost (count:poisson)",
        "model_version": model_version,
        "total_parts": artifact["total_parts"],
        "horizon_days": horizon_days,
        "rows_written": rows_written,
        "metrics": val_metrics,
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    res = train_forecasting_model(horizon_days=30, write_to_db=True)
    print(res)
