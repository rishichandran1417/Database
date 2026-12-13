"""
Feature engineering module for KSRTC Global XGBoost (count:poisson) demand forecasting.
Builds continuous zero-filled daily demand per part from inventory_transactions
and leakage-free 28-day-shifted lags, rolling means, Kerala calendar & festival features.
"""

from datetime import date, timedelta
from typing import Dict, List, Set, Tuple
import pandas as pd
import numpy as np


FEATURE_COLUMNS: List[str] = [
    "part_id",
    "part_category",
    "lag_28",
    "lag_35",
    "lag_364",
    "rolling_mean_7_shift_28",
    "rolling_mean_28_shift_28",
    "rolling_mean_91_shift_28",
    "day_of_week",
    "month",
    "is_kerala_holiday",
    "is_onam_window",
    "is_sabarimala_season",
]

# Atham to Thiruvonam (+2 post-Onam days) windows per year
ONAM_WINDOWS: Dict[int, Tuple[date, date]] = {
    2021: (date(2021, 8, 12), date(2021, 8, 23)),
    2022: (date(2022, 8, 30), date(2022, 9, 10)),
    2023: (date(2023, 8, 20), date(2023, 8, 31)),
    2024: (date(2024, 9, 6), date(2024, 9, 17)),
    2025: (date(2025, 8, 26), date(2025, 9, 7)),
    2026: (date(2026, 8, 17), date(2026, 8, 28)),
    2027: (date(2027, 9, 3), date(2027, 9, 14)),
}

FIXED_KERALA_HOLIDAYS: Set[Tuple[int, int]] = {
    (1, 26),   # Republic Day
    (4, 14),   # Vishu / Ambedkar Jayanti
    (4, 15),   # Vishu (observed)
    (5, 1),    # May Day
    (8, 15),   # Independence Day
    (10, 2),   # Gandhi Jayanti
    (11, 1),   # Kerala Piravi
    (12, 25),  # Christmas
}


def is_sabarimala_season(d: date) -> int:
    """Sabarimala pilgrimage peak season: Nov 16 through Jan 20."""
    return 1 if ((d.month == 11 and d.day >= 16) or d.month == 12 or (d.month == 1 and d.day <= 20)) else 0


def is_onam_window(d: date) -> int:
    """10-day Onam festival window for Kerala."""
    win = ONAM_WINDOWS.get(d.year)
    if win is not None:
        return 1 if (win[0] <= d <= win[1]) else 0
    return 1 if ((d.month == 8 and d.day >= 22) or (d.month == 9 and d.day <= 5)) else 0


def is_kerala_holiday(d: date) -> int:
    """Kerala public/gazetted holidays including fixed dates and Thiruvonam core days."""
    if (d.month, d.day) in FIXED_KERALA_HOLIDAYS:
        return 1
    win = ONAM_WINDOWS.get(d.year)
    if win is not None:
        # First Onam & Thiruvonam are the final 3 days of the window
        core_start = win[1] - timedelta(days=3)
        if core_start <= d <= win[1]:
            return 1
    return 0


def build_continuous_daily_series(
    df_raw: pd.DataFrame,
    target_col: str = "quantity_consumed",
) -> pd.DataFrame:
    """
    Reindexes each part_id over the continuous daily calendar [min_date, max_date],
    filling missing days with 0 consumption.

    Assumption: Days without an `Issue` transaction are treated as 0 demand.
    This does not separate true zero-demand days from stockout days or missing
    transaction logs, so demand may be underestimated during stockout periods.
    """
    if df_raw.empty:
        return df_raw

    df = df_raw.copy()
    if "date" not in df.columns and "transaction_date" in df.columns:
        df["date"] = df["transaction_date"]
    if target_col not in df.columns and "issue_consumption_quantity" in df.columns:
        df[target_col] = df["issue_consumption_quantity"]
    if "part_category" not in df.columns:
        df["part_category"] = "General"

    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df[target_col] = pd.to_numeric(df[target_col], errors="coerce").fillna(0.0).clip(lower=0.0)
    df["part_category"] = df["part_category"].fillna("General").astype(str)

    cat_map = df.groupby("part_id")["part_category"].first().to_dict()
    agg = df.groupby(["part_id", "date"], as_index=False)[target_col].sum()

    min_d = agg["date"].min()
    max_d = agg["date"].max()
    all_dates = pd.date_range(min_d, max_d, freq="D")
    all_parts = sorted(agg["part_id"].unique().tolist())

    idx = pd.MultiIndex.from_product([all_parts, all_dates], names=["part_id", "date"])
    full = agg.set_index(["part_id", "date"]).reindex(idx, fill_value=0.0).reset_index()
    full["part_category"] = full["part_id"].map(cat_map).fillna("General")
    return full.sort_values(["part_id", "date"]).reset_index(drop=True)


def add_calendar_features(df: pd.DataFrame) -> pd.DataFrame:
    """Adds calendar and Kerala seasonality columns from df['date']."""
    dates_py = df["date"].dt.date
    df["day_of_week"] = df["date"].dt.dayofweek.astype(int)
    df["month"] = df["date"].dt.month.astype(int)
    df["is_kerala_holiday"] = [is_kerala_holiday(d) for d in dates_py]
    df["is_onam_window"] = [is_onam_window(d) for d in dates_py]
    df["is_sabarimala_season"] = [is_sabarimala_season(d) for d in dates_py]
    df["part_category"] = df["part_category"].fillna("General").astype("category")
    return df


def build_time_series_features(
    df_raw: pd.DataFrame,
    target_col: str = "quantity_consumed",
    fill_missing_days: bool = True,
) -> pd.DataFrame:
    """
    Computes leakage-free 28-day-shifted lag & rolling features plus Kerala calendar features.
    """
    if df_raw.empty:
        return df_raw

    df = build_continuous_daily_series(df_raw, target_col=target_col) if fill_missing_days else df_raw.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    if "part_category" not in df.columns:
        df["part_category"] = "General"
    df = df.sort_values(by=["part_id", "date"]).reset_index(drop=True)

    grouped = df.groupby("part_id")[target_col]
    df["lag_28"] = grouped.shift(28)
    df["lag_35"] = grouped.shift(35)
    df["lag_364"] = grouped.shift(364)

    shifted_28 = grouped.shift(28)
    df["rolling_mean_7_shift_28"] = shifted_28.groupby(df["part_id"]).transform(
        lambda x: x.rolling(window=7, min_periods=1).mean()
    )
    df["rolling_mean_28_shift_28"] = shifted_28.groupby(df["part_id"]).transform(
        lambda x: x.rolling(window=28, min_periods=1).mean()
    )
    df["rolling_mean_91_shift_28"] = shifted_28.groupby(df["part_id"]).transform(
        lambda x: x.rolling(window=91, min_periods=1).mean()
    )

    df = add_calendar_features(df)
    return df
